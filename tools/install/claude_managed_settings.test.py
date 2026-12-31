"""D-79 retirement of MEM_DISTILL_ENABLE and the autoMemoryEnabled managed field.

Exercises `_merge_claude_settings`/`_claude_managed_values`/`_claude_settings_health`
in isolation: a prior release's managed env key must be dropped only when the
user never changed it away, and `autoMemoryEnabled` merges like `statusLine`
(apply when absent, keep-and-report when the user set a conflicting value).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import claude_settings_config  # noqa: E402
import fixture_env  # noqa: E402
import runtime_activation  # noqa: E402

HOOKS = {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]}
STATUS_LINE = {
    "type": "command",
    "command": runtime_activation.CLAUDE_STATUSLINE_COMMAND,
    "refreshInterval": 60,
}


class ClaudeManagedSettingsTests(unittest.TestCase):
    def setUp(self):
        # These cases isolate retirement and the statusLine/autoMemoryEnabled merge; the
        # identity env keys the shipped settings now manage are covered in
        # runtime_activation.test.py (ClaudeManagedEnvTest).
        patcher = mock.patch.object(runtime_activation, "CLAUDE_MANAGED_ENV_KEYS", ())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fixture(self, tmp, *, auto_memory=False):
        active_root = Path(tmp) / "source"
        source_settings = active_root / "adapters" / "claude" / "settings.json"
        source_settings.parent.mkdir(parents=True)
        source_settings.write_text(
            json.dumps(
                {
                    "autoMemoryEnabled": auto_memory,
                    "hooks": HOOKS,
                    "statusLine": STATUS_LINE,
                }
            ),
            encoding="utf-8",
        )
        claude_home = Path(tmp) / "claude-home"
        claude_home.mkdir()
        return active_root, claude_home

    def _write_user_settings(self, claude_home, data):
        (claude_home / "settings.json").write_text(json.dumps(data), encoding="utf-8")

    def _read_user_settings(self, claude_home):
        return json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))

    def test_retired_env_key_is_dropped_when_user_never_changed_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            self._write_user_settings(
                claude_home,
                {
                    "hooks": {},
                    "statusLine": STATUS_LINE,
                    "env": {"MEM_DISTILL_ENABLE": "1", "USER_FLAG": "keep"},
                },
            )
            previous = {
                "managed_config": {
                    "claude_hooks": {},
                    "claude_values": {
                        "statusLine": STATUS_LINE,
                        "env": {"MEM_DISTILL_ENABLE": "1"},
                    },
                }
            }
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                result = runtime_activation._merge_claude_settings(active_root, previous)
            self.assertEqual(result["conflicts"], [])
            settings = self._read_user_settings(claude_home)
            self.assertNotIn("MEM_DISTILL_ENABLE", settings["env"])
            self.assertEqual(settings["env"]["USER_FLAG"], "keep")

    def test_retired_env_key_is_kept_and_reported_when_user_changed_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            self._write_user_settings(
                claude_home,
                {
                    "hooks": {},
                    "statusLine": STATUS_LINE,
                    "env": {"MEM_DISTILL_ENABLE": "0", "USER_FLAG": "keep"},
                },
            )
            previous = {
                "managed_config": {
                    "claude_hooks": {},
                    "claude_values": {
                        "statusLine": STATUS_LINE,
                        "env": {"MEM_DISTILL_ENABLE": "1"},
                    },
                }
            }
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                result = runtime_activation._merge_claude_settings(active_root, previous)
            self.assertIn("env.MEM_DISTILL_ENABLE", result["conflicts"])
            settings = self._read_user_settings(claude_home)
            self.assertEqual(settings["env"]["MEM_DISTILL_ENABLE"], "0")
            self.assertEqual(settings["env"]["USER_FLAG"], "keep")

    def test_no_env_object_is_forced_when_nothing_is_managed_or_retired(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            self._write_user_settings(
                claude_home, {"hooks": {}, "statusLine": STATUS_LINE}
            )
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                result = runtime_activation._merge_claude_settings(active_root, None)
            self.assertEqual(result["conflicts"], [])
            settings = self._read_user_settings(claude_home)
            self.assertNotIn("env", settings)

    def test_a_second_merge_with_identical_bytes_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            self._write_user_settings(claude_home, {"hooks": {}, "statusLine": STATUS_LINE})
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                first = runtime_activation._merge_claude_settings(active_root, None)
                previous = {"managed_config": {"claude_hooks": first["managed_hooks"],
                                               "claude_values": first["managed_values"]}}
                with mock.patch.object(runtime_activation, "_atomic_json") as write:
                    second = runtime_activation._merge_claude_settings(active_root, previous)
            write.assert_not_called()
            self.assertEqual(second["added"], 0)

    def test_a_user_edit_between_read_and_write_survives_the_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            config = claude_home / "settings.json"
            self._write_user_settings(claude_home, {"hooks": {}, "statusLine": STATUS_LINE,
                                                    "env": {"USER_FLAG": "before"}})
            real_migrate = runtime_activation.herdr_integration.migrate_hook_data
            edited = []

            def edit_once(data, *args, **kwargs):
                if not edited:
                    edited.append(True)
                    current = json.loads(config.read_text(encoding="utf-8"))
                    current["env"]["USER_FLAG"] = "after"
                    current["userKey"] = "kept"
                    config.write_text(json.dumps(current), encoding="utf-8")
                return real_migrate(data, *args, **kwargs)

            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}), \
                 mock.patch.object(runtime_activation.herdr_integration, "migrate_hook_data", edit_once):
                runtime_activation._merge_claude_settings(active_root, None)
            settings = self._read_user_settings(claude_home)
            self.assertEqual(settings["env"]["USER_FLAG"], "after")
            self.assertEqual(settings["userKey"], "kept")
            self.assertIn("SessionStart", settings["hooks"])

    def test_a_user_edit_between_read_and_write_survives_the_unmerge(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            config = claude_home / "settings.json"
            self._write_user_settings(claude_home, {
                "hooks": HOOKS, "statusLine": STATUS_LINE, "env": {"USER_FLAG": "before"}})
            state = {"managed_config": {"claude_hooks": HOOKS,
                                        "claude_values": {"statusLine": STATUS_LINE, "env": {}}}}
            real_without = runtime_activation._recorded_hook_keys
            edited = []

            def edit_once(entries):
                if not edited:
                    edited.append(True)
                    current = json.loads(config.read_text(encoding="utf-8"))
                    current["env"]["USER_FLAG"] = "after"
                    current["userKey"] = "kept"
                    config.write_text(json.dumps(current), encoding="utf-8")
                return real_without(entries)

            with mock.patch.object(runtime_activation, "_recorded_hook_keys", edit_once):
                restored = runtime_activation._unmerge_claude_settings_file(
                    state, "global", config_path=config)
            self.assertEqual(restored, [str(config)])
            settings = self._read_user_settings(claude_home)
            self.assertEqual(settings["env"]["USER_FLAG"], "after")
            self.assertEqual(settings["userKey"], "kept")
            self.assertNotIn("SessionStart", settings.get("hooks", {}))

    # The two write-boundary races: an edit after the merge's own comparison but
    # before the write captured its expectation (A: entering `_atomic_json`), and
    # one landing while the temp file is written (B: entering `atomic_write_bytes`).
    # A must keep the edit; B must re-merge and succeed rather than fail the install.
    def _edit_settings(self, config):
        current = json.loads(config.read_text(encoding="utf-8"))
        current.setdefault("env", {})["USER_FLAG"] = "after"
        current["userKey"] = "kept"
        config.write_text(json.dumps(current), encoding="utf-8")

    def _edit_before(self, owner, name, config):
        real = getattr(owner, name)
        edited = []

        def wrapper(*args, **kwargs):
            target = Path(getattr(args[0], "target", args[0]))
            if not edited and target.name == "settings.json":
                edited.append(True)
                self._edit_settings(config)
            return real(*args, **kwargs)

        return mock.patch.object(owner, name, wrapper), edited

    def _merge_with_edit(self, tmp, owner_name):
        active_root, claude_home = self._fixture(tmp)
        config = claude_home / "settings.json"
        self._write_user_settings(claude_home, {"hooks": {}, "statusLine": STATUS_LINE,
                                                "env": {"USER_FLAG": "before"}})
        owner = runtime_activation if owner_name == "_atomic_json" else runtime_activation.safe_fs
        patch, edited = self._edit_before(owner, owner_name, config)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}), patch:
            result = runtime_activation._merge_claude_settings(active_root, None)
        self.assertEqual(edited, [True])
        settings = self._read_user_settings(claude_home)
        self.assertEqual(settings["env"]["USER_FLAG"], "after")
        self.assertEqual(settings["userKey"], "kept")
        self.assertIn("SessionStart", settings["hooks"])
        return result

    def _unmerge_with_edit(self, tmp, owner_name):
        active_root, claude_home = self._fixture(tmp)
        config = claude_home / "settings.json"
        self._write_user_settings(claude_home, {
            "hooks": HOOKS, "statusLine": STATUS_LINE, "env": {"USER_FLAG": "before"}})
        state = {"managed_config": {"claude_hooks": HOOKS,
                                    "claude_values": {"statusLine": STATUS_LINE, "env": {}}}}
        owner = runtime_activation if owner_name == "_atomic_json" else runtime_activation.safe_fs
        patch, edited = self._edit_before(owner, owner_name, config)
        with patch:
            restored = runtime_activation._unmerge_claude_settings_file(
                state, "global", config_path=config)
        self.assertEqual(edited, [True])
        self.assertEqual(restored, [str(config)])
        settings = self._read_user_settings(claude_home)
        self.assertEqual(settings["env"]["USER_FLAG"], "after")
        self.assertEqual(settings["userKey"], "kept")
        self.assertNotIn("SessionStart", settings.get("hooks", {}))
        self.assertNotIn("statusLine", settings)

    def test_an_edit_before_the_write_captures_its_expectation_survives_the_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._merge_with_edit(tmp, "_atomic_json")

    def test_an_edit_during_the_atomic_write_is_re_merged_not_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._merge_with_edit(tmp, "atomic_write_bytes")
            self.assertEqual(result["added"], 1)

    def test_an_edit_before_the_write_captures_its_expectation_survives_the_unmerge(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._unmerge_with_edit(tmp, "_atomic_json")

    def test_an_edit_during_the_atomic_write_is_re_unmerged_not_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._unmerge_with_edit(tmp, "atomic_write_bytes")

    def test_a_settings_file_that_never_settles_fails_with_what_to_do(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            config = claude_home / "settings.json"
            self._write_user_settings(claude_home, {"hooks": {}, "statusLine": STATUS_LINE})
            real = runtime_activation.safe_fs.atomic_write_bytes
            count = []

            def always_edit(auth, *args, **kwargs):
                if auth.target.name == "settings.json":
                    count.append(True)
                    self._edit_settings(config)
                    current = json.loads(config.read_text(encoding="utf-8"))
                    current["userKey"] = f"edit-{len(count)}"
                    config.write_text(json.dumps(current), encoding="utf-8")
                return real(auth, *args, **kwargs)

            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}), \
                 mock.patch.object(runtime_activation.safe_fs, "atomic_write_bytes", always_edit):
                with self.assertRaises(runtime_activation.ActivationError) as caught:
                    runtime_activation._merge_claude_settings(active_root, None)
            self.assertIn("Close Claude and your editor", str(caught.exception))
            self.assertEqual(self._read_user_settings(claude_home)["userKey"], "edit-3")

    def test_unmerge_with_nothing_managed_does_not_touch_the_settings_path(self):
        with mock.patch.object(runtime_activation, "_config_path") as resolve:
            restored = runtime_activation._unmerge_claude_settings_file(
                {"managed_config": {}}, "global")
        self.assertEqual(restored, [])
        resolve.assert_not_called()

    def test_auto_memory_enabled_applies_default_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp, auto_memory=False)
            self._write_user_settings(
                claude_home, {"hooks": {}, "statusLine": STATUS_LINE}
            )
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                result = runtime_activation._merge_claude_settings(active_root, None)
            self.assertEqual(result["conflicts"], [])
            settings = self._read_user_settings(claude_home)
            self.assertIs(settings["autoMemoryEnabled"], False)

    def test_auto_memory_enabled_conflict_keeps_user_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp, auto_memory=False)
            self._write_user_settings(
                claude_home,
                {"hooks": {}, "statusLine": STATUS_LINE, "autoMemoryEnabled": True},
            )
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                result = runtime_activation._merge_claude_settings(active_root, None)
            self.assertIn("autoMemoryEnabled", result["conflicts"])
            settings = self._read_user_settings(claude_home)
            self.assertIs(settings["autoMemoryEnabled"], True)

    def test_auto_memory_enabled_reapplies_after_user_reverts_to_previous_managed_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp, auto_memory=False)
            self._write_user_settings(
                claude_home,
                {"hooks": {}, "statusLine": STATUS_LINE, "autoMemoryEnabled": False},
            )
            previous = {
                "managed_config": {
                    "claude_hooks": {},
                    "claude_values": {"statusLine": STATUS_LINE, "autoMemoryEnabled": False},
                }
            }
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                result = runtime_activation._merge_claude_settings(active_root, previous)
            self.assertEqual(result["conflicts"], [])
            settings = self._read_user_settings(claude_home)
            self.assertIs(settings["autoMemoryEnabled"], False)

    def test_stale_shaped_hooks_with_gone_files_are_dropped_with_backup(self):
        # A fresh install over old settings has no recorded previous state, so
        # the previous-release retirement cannot see these registrations. The
        # old checkout root carries the harness manifest (that is what makes
        # it an owned root); its run-hook.sh is gone.
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            old_root = Path(tmp) / "hearting-old"
            (old_root / "hooks").mkdir(parents=True)
            (old_root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
            dispatch = f'sh "{old_root}/hooks/run-hook.sh"'
            user_hooks = {
                "Stop": [{"matcher": "startup", "hooks": [{
                    "type": "command",
                    "command": f'{dispatch} exec retired-thing.py --harness claude',
                }]}],
                "PreToolUse": [{"matcher": "*", "hooks": [{
                    "type": "command",
                    "command": f'{dispatch} python3 retired-script.py',
                }, {
                    "type": "command",
                    "command": 'sh "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/run-hook.sh" python3 retired-script.py',
                }, {
                    "type": "command",
                    "command": 'bash "$HOME/.claude/hooks/my-own.sh"',
                }, {
                    "type": "command",
                    "command": 'bash "$HOME/my-own.sh"',
                }]}],
            }
            settings = {"hooks": user_hooks, "statusLine": STATUS_LINE,
                        "autoMemoryEnabled": False}
            self._write_user_settings(claude_home, settings)
            original_bytes = (claude_home / "settings.json").read_bytes()
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                result = runtime_activation._merge_claude_settings(active_root, {"active_root": str(old_root)})
            merged = self._read_user_settings(claude_home)
            # Both checkout-root registrations are gone; the current-location
            # registration (governed by the retired-name retirement) and the
            # user's own hooks stay.
            self.assertNotIn("Stop", merged["hooks"])
            kept = merged["hooks"]["PreToolUse"][0]["hooks"]
            self.assertEqual([hook["command"] for hook in kept],
                             ['sh "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/run-hook.sh" python3 retired-script.py',
                              'bash "$HOME/.claude/hooks/my-own.sh"', 'bash "$HOME/my-own.sh"'])
            self.assertEqual(sorted(result["stale_hooks_removed"]),
                             ["PreToolUse", "Stop"])
            self.assertTrue(any("stale hearting hook registrations" in line
                                for line in result["report_lines"]), result["report_lines"])
            backups = sorted(claude_home.glob("settings.json.pre-hearting-stale-hooks-*"))
            self.assertEqual(len(backups), 1, backups)
            self.assertEqual(backups[0].read_bytes(), original_bytes)

    def test_another_tools_run_hook_outside_owned_roots_is_preserved(self):
        # Review repro (1): a same-named dispatcher under a root Hearting does
        # not own is another tool's hook, however missing its file is.
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            foreign = {"type": "command",
                       "command": 'sh "/my-custom/hooks/run-hook.sh" custom'}
            self._write_user_settings(claude_home, {
                "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [foreign]}]},
                "statusLine": STATUS_LINE, "autoMemoryEnabled": False})
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                runtime_activation._merge_claude_settings(active_root, None)
            merged = self._read_user_settings(claude_home)
            commands = [hook["command"] for group in merged["hooks"]["SessionStart"]
                        for hook in group["hooks"]]
            self.assertIn(foreign["command"], commands)
            self.assertFalse(list(claude_home.glob("settings.json.pre-hearting-stale-hooks-*")))
            statusline = claude_home / "statusline.sh"
            statusline.write_text("#!/bin/sh\n", encoding="utf-8")
            statusline.chmod(0o755)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                _missing, conflicts = runtime_activation._claude_settings_health(active_root)
            self.assertNotIn("hooks.SessionStart", conflicts)

    def test_backup_failure_aborts_the_merge_with_settings_untouched(self):
        # Review repro (2): no backup, no cleanup — the round leaves the
        # settings byte-identical instead of deleting without a copy.
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            old_root = Path(tmp) / "hearting-old"
            (old_root / "hooks").mkdir(parents=True)
            (old_root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
            self._write_user_settings(claude_home, {
                "hooks": {"Stop": [{"matcher": "startup", "hooks": [{
                    "type": "command",
                    "command": f'sh "{old_root}/hooks/run-hook.sh" exec retired-thing.py',
                }]}]},
                "statusLine": STATUS_LINE, "autoMemoryEnabled": False})
            before = (claude_home / "settings.json").read_bytes()
            real_open = Path.open

            def refusing_open(self_path, *args, **kwargs):
                if ".pre-hearting-stale-hooks-" in self_path.name:
                    raise PermissionError("backup denied")
                return real_open(self_path, *args, **kwargs)

            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}), \
                 mock.patch.object(Path, "open", refusing_open):
                with self.assertRaises(runtime_activation.ActivationError):
                    runtime_activation._merge_claude_settings(active_root, {"active_root": str(old_root)})
            self.assertEqual((claude_home / "settings.json").read_bytes(), before)

    def test_an_old_root_spelling_of_a_current_hook_is_respelled_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            old_root = Path(tmp) / "hearting-old"
            (old_root / "hooks").mkdir(parents=True)
            (old_root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
            source_path = active_root / "adapters/claude/settings.json"
            source_command = 'python3 "$HOME/.claude/hooks/projection.py"'
            source_path.write_text(json.dumps({
                "autoMemoryEnabled": False,
                "statusLine": STATUS_LINE,
                "hooks": {"UserPromptSubmit": [{"matcher": "*", "hooks": [
                    {"type": "command", "command": source_command}]}]},
            }), encoding="utf-8")
            self._write_user_settings(claude_home, {
                "hooks": {"UserPromptSubmit": [{"matcher": "*", "hooks": [{
                    "type": "command",
                    "command": f'python3 "{old_root}/hooks/projection.py"',
                    "timeout": 123,
                }]}]},
                "statusLine": STATUS_LINE, "autoMemoryEnabled": False})
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                runtime_activation._merge_claude_settings(active_root, None)
            groups = self._read_user_settings(claude_home)["hooks"]["UserPromptSubmit"]
            commands = [h["command"] for g in groups for h in g["hooks"]]
            self.assertIn(f'python3 "{old_root}/hooks/projection.py"', commands)
            self.assertIn(source_command, commands)

    def test_respell_never_rewrites_an_outside_root_hook_with_the_same_tail(self):
        # Review repro (3): an identical tail under a foreign root is that
        # tool's own script, not a spelling of Hearting's hook.
        entries = [{"matcher": "*", "hooks": [
            {"type": "command", "command": "/other-tool/hooks/check.sh --same"}]}]
        source = [{"matcher": "*", "hooks": [
            {"type": "command", "command": "/hearting/hooks/check.sh --same"}]}]
        updated, changed = runtime_activation._respell_claude_managed_hooks(entries, source)
        self.assertFalse(changed)
        self.assertEqual(updated, entries)

    def test_health_names_a_stale_shaped_hook_under_another_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            old_root = Path(tmp) / "hearting-old"
            (old_root / "hooks").mkdir(parents=True)
            (old_root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
            (old_root / "hooks" / "run-hook.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            self._write_user_settings(claude_home, {
                "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{
                    "type": "command",
                    "command": f'sh "{old_root}/hooks/run-hook.sh" exec retired-thing.py',
                }]}]},
                "statusLine": STATUS_LINE, "autoMemoryEnabled": False})
            statusline = claude_home / "statusline.sh"
            statusline.write_text("#!/bin/sh\n", encoding="utf-8")
            statusline.chmod(0o755)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                _missing, conflicts = runtime_activation._claude_settings_health(active_root)
            self.assertTrue(any(item.startswith("hooks.SessionStart:") for item in conflicts))

    def test_health_reports_missing_and_conflicting_auto_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp, auto_memory=False)
            self._write_user_settings(
                claude_home,
                {"hooks": HOOKS, "statusLine": STATUS_LINE},
            )
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                missing, conflicts = runtime_activation._claude_settings_health(active_root)
            self.assertTrue(missing)
            self.assertEqual(conflicts, [])

            self._write_user_settings(
                claude_home,
                {"hooks": HOOKS, "statusLine": STATUS_LINE, "autoMemoryEnabled": True},
            )
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                missing, conflicts = runtime_activation._claude_settings_health(active_root)
            self.assertIn("autoMemoryEnabled", conflicts)

    def test_health_ignores_env_when_nothing_is_managed(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp, auto_memory=False)
            self._write_user_settings(
                claude_home,
                {
                    "hooks": HOOKS,
                    "statusLine": STATUS_LINE,
                    "autoMemoryEnabled": False,
                    "env": {"USER_FLAG": "keep"},
                },
            )
            statusline = claude_home / "statusline.sh"
            statusline.write_text("#!/bin/sh\n", encoding="utf-8")
            statusline.chmod(0o755)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                missing, conflicts = runtime_activation._claude_settings_health(active_root)
            self.assertFalse(missing)
            self.assertEqual(conflicts, [])

    def test_idle_health_requires_the_key_only_when_the_source_declares_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home = self._fixture(tmp)
            source_path = active_root / "adapters/claude/settings.json"
            source = json.loads(source_path.read_text())
            settings = dict(source)
            self._write_user_settings(claude_home, settings)
            statusline = claude_home / "statusline.sh"
            statusline.write_text("#!/bin/sh\n")
            statusline.chmod(0o755)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR":str(claude_home)}):
                self.assertEqual(runtime_activation._claude_settings_health(active_root), (False, []))
                source["idleCompaction"] = False
                source_path.write_text(json.dumps(source))
                self.assertTrue(runtime_activation._claude_settings_health(active_root)[0])
                settings["idleCompaction"] = False
                self._write_user_settings(claude_home, settings)
                self.assertEqual(runtime_activation._claude_settings_health(active_root), (False, []))



    def test_unrecorded_user_hooks_are_preserved_and_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            active, home = self._fixture(tmp)
            foreign = Path(tmp) / "other"; (foreign / "hooks").mkdir(parents=True)
            (foreign / "harness-manifest.json").write_text('{"name":"other"}')
            commands = [f'{home}/hooks/run-hook.sh custom',
                        f'{foreign}/hooks/run-hook.sh custom',
                        f'python3 /foreign/hooks/run-hook.sh --config {active}/missing.json',
                        f'env MODE=user {home}/hooks/check.sh --same']
            entries = [{"hooks": [{"type": "command", "command": c} for c in commands]}]
            self._write_user_settings(home, {"hooks": {"Stop": entries}, "statusLine": STATUS_LINE})
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}):
                runtime_activation._merge_claude_settings(active, None)
                actual = self._read_user_settings(home)["hooks"]
                self.assertEqual([h["command"] for h in actual["Stop"][0]["hooks"]], commands)
                named = runtime_activation._stale_claude_hook_events(active, actual, "global")
                for command in commands:
                    self.assertTrue(any(command in item for item in named), named)

    def test_recorded_exact_retired_hook_is_removed_with_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            active, home = self._fixture(tmp)
            old = {"type": "command", "command": "sh /other/hooks/run-hook.sh old"}
            different = {"type": "command", "command": "sh /other/hooks/run-hook.sh other"}
            original = {"hooks": {"Stop": [{"matcher": "*", "hooks": [old, different]}]}, "statusLine": STATUS_LINE}
            self._write_user_settings(home, original)
            before = (home / "settings.json").read_bytes()
            previous = {"managed_config": {"claude_hooks": {"Stop": [{"matcher": "*", "hooks": [old]}]}}}
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}):
                runtime_activation._merge_claude_settings(active, previous)
            self.assertEqual(self._read_user_settings(home)["hooks"]["Stop"][0]["hooks"], [different])
            backups = list(home.glob("settings.json.pre-hearting-stale-hooks-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), before)

    def test_dispatcher_requires_recorded_root_and_strict_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "old"; root.mkdir()
            script = root / "hooks" / "run-hook.sh"
            # The prior state's real shape: activate records source_root and active_root.
            previous = {"schema": 1, "runtime": "claude", "source_root": "/elsewhere/src", "active_root": str(root)}
            self.assertTrue(runtime_activation._recorded_old_dispatcher(f'sh "{script}" python3 old.py', previous))
            for command in (f'env X=1 {script} old.py', f'python3 /foreign/hooks/run-hook.sh {script}',
                            f'{script} old.py; echo user'):
                self.assertFalse(runtime_activation._recorded_old_dispatcher(command, previous), command)
            # A dev install recorded its checkout as source_root: the same strict shape counts there too,
            # and a key the state never writes is never authority.
            self.assertTrue(runtime_activation._recorded_old_dispatcher(str(script), {"source_root": str(root)}))
            self.assertFalse(runtime_activation._recorded_old_dispatcher(str(script), {"agent_home": str(root)}))
            script.parent.mkdir(); script.write_text("owned")
            self.assertFalse(runtime_activation._recorded_old_dispatcher(str(script), previous))

    def test_unrecorded_command_with_different_environment_is_never_respelled(self):
        source = [{"hooks": [{"command": "env MODE=hearting /old/hooks/check.sh --same"}]}]
        user = [{"hooks": [{"command": "env MODE=user /old/hooks/check.sh --same"}]}]
        result, changed = runtime_activation._respell_claude_managed_hooks(user, source)
        self.assertFalse(changed)
        self.assertEqual(result, user)


class RewakeLineTests(unittest.TestCase):
    """The one line a Claude window shows for a wake, in the settings an install merges."""

    REPO = HERE.parents[1]
    WORK = {"ko": "Hearting 알림 — 맡긴 일에 소식이 있음",
            "en": "Hearting notice — there is news of work this window gave out"}
    WATCH = {"ko": "Hearting 알림 — 지켜보던 다른 창에서 소식이 있음",
             "en": "Hearting notice — there is news from another window this one watches"}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "claude-home"
        self.home.mkdir()
        self.path = self.home / "settings.json"
        self.shipped = json.loads((self.REPO / "adapters/claude/settings.json").read_text(encoding="utf-8"))
        environment = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)

    def merge(self, language, previous=None):
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
            result = runtime_activation._merge_claude_settings(self.REPO, previous)
        return result, {"managed_config": {"claude_hooks": result["managed_hooks"],
                                           "claude_values": result["managed_values"]}}

    def settings(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    @staticmethod
    def rewakes(hooks):
        return [(event, hook["command"].rsplit(" ", 1)[-1], hook.get("rewakeSummary"))
                for event, groups in hooks.items() for group in groups for hook in group["hooks"]
                if hook.get("asyncRewake")]

    def expected(self, language):
        owner, watch = "dispatch-owner-rewake.py", "peer-steward-rewake.py"
        return [("PostToolUse", owner, self.WORK[language]), ("PostToolUse", watch, self.WATCH[language]),
                ("SessionStart", owner, self.WORK[language]), ("Stop", owner, self.WORK[language])]

    def before(self):
        """The shipped hooks of a release that had no line yet."""
        hooks = json.loads(json.dumps(self.shipped["hooks"]))
        for groups in hooks.values():
            for group in groups:
                for hook in group["hooks"]:
                    hook.pop("rewakeSummary", None)
        return hooks

    def test_the_shipped_settings_carry_the_catalog_english(self):
        self.assertEqual(self.rewakes(self.shipped["hooks"]), self.expected("en"))
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            lines = claude_settings_config.rewake_lines()
        self.assertEqual(set(lines), {*self.WORK.values(), *self.WATCH.values()})

    def test_an_installed_user_gets_the_lines_once_and_keeps_their_own_hooks(self):
        old = self.before()
        mine = {"matcher": "*", "hooks": [
            {"type": "command", "command": "my-own-wake", "asyncRewake": True, "rewakeSummary": "mine"},
            {"type": "command", "command": "my-plain-hook"}]}
        installed = json.loads(json.dumps(old))
        installed["Stop"].insert(1, mine)
        self.path.write_text(json.dumps({**self.shipped, "hooks": installed}), encoding="utf-8")
        result, previous = self.merge("ko", {"managed_config": {"claude_hooks": old}})
        got = self.settings()["hooks"]
        self.assertEqual(got["Stop"].pop(1), mine)
        self.assertEqual(self.rewakes(got), self.expected("ko"))
        self.assertEqual({event: len(groups) for event, groups in got.items()},
                         {event: len(groups) for event, groups in old.items()})
        # Nothing was retired, so nothing says it was and no spare copy is left.
        self.assertEqual((result["added"], result["stale_hooks_removed"]), (0, []))
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), ["settings.json"])
        settled = self.path.read_bytes()
        for _ in range(2):
            _, previous = self.merge("ko", previous)
            self.assertEqual(self.path.read_bytes(), settled)

    def test_the_lines_follow_a_changed_language_and_neither_reads_as_broken(self):
        _, previous = self.merge("ko")
        for language in ("en", "ko"):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}), \
                    mock.patch.object(runtime_activation.paths, "runtime_home", return_value=self.home), \
                    mock.patch.object(runtime_activation, "_hook_command_files_present", return_value=True):
                (self.home / "statusline.sh").write_text("#!/bin/sh\n")
                (self.home / "statusline.sh").chmod(0o755)
                self.assertEqual(runtime_activation._claude_settings_health(self.REPO), (False, []))
            _, previous = self.merge(language, previous)
            self.assertEqual(self.rewakes(self.settings()["hooks"]), self.expected(language))

    def test_a_first_copy_and_a_tuned_hook_follow_the_language_but_a_changed_line_stays(self):
        settings = json.loads(json.dumps(self.shipped))        # copied whole before anything is recorded
        settings["hooks"]["Stop"][1]["hooks"][0]["timeout"] = 99
        settings["hooks"]["SessionStart"][1]["hooks"][0]["rewakeSummary"] = "my words"
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        self.merge("ko")
        got = self.settings()["hooks"]
        expected = self.expected("ko")
        expected[2] = (*expected[2][:2], "my words")
        self.assertEqual(self.rewakes(got), expected)
        self.assertEqual(got["Stop"][1]["hooks"][0]["timeout"], 99)

    def test_an_unreadable_catalog_leaves_the_shipped_words(self):
        # An empty line would make Claude drop the hook, and with it every completion.
        with mock.patch.object(claude_settings_config, "rewake_lines", return_value={}):
            self.merge("ko")
        self.assertEqual(self.rewakes(self.settings()["hooks"]), self.expected("en"))


class LeftArrowDefaultTests(unittest.TestCase):
    """`leftArrowOpensAgents=false` lives in Claude's global config file, not settings.json."""

    KEY = "leftArrowOpensAgents"
    setUp = ClaudeManagedSettingsTests.setUp
    _fixture = ClaudeManagedSettingsTests._fixture
    _write_user_settings = ClaudeManagedSettingsTests._write_user_settings
    _read_user_settings = ClaudeManagedSettingsTests._read_user_settings

    def _setup(self, tmp, global_config=None):
        active_root, claude_home = self._fixture(tmp)
        self._write_user_settings(claude_home, {"hooks": {}, "statusLine": STATUS_LINE})
        target = claude_home / ".claude.json"
        if global_config is not None:
            target.write_text(json.dumps(global_config), encoding="utf-8")
        return active_root, claude_home, target

    def _install(self, active_root, claude_home, previous=None):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
            return runtime_activation._merge_claude_settings(active_root, previous)

    def _uninstall(self, claude_home, values):
        state = {"managed_config": {"claude_values": values}}
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
            return runtime_activation._unmerge_claude_settings(state, "global")

    def test_absent_key_is_added_and_other_keys_and_order_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(
                tmp, {"zeta": 1, "numStartups": 7, "alpha": {"k": "v"}})
            result = self._install(active_root, claude_home)
            data = json.loads(target.read_text())
            self.assertEqual(list(data), ["zeta", "numStartups", "alpha", self.KEY])
            self.assertIs(data[self.KEY], False)
            self.assertEqual((data["zeta"], data["numStartups"], data["alpha"]), (1, 7, {"k": "v"}))
            self.assertIs(result["managed_values"][self.KEY], False)
            self.assertTrue(any(self.KEY in line for line in result["report_lines"]))
            self.assertNotIn(self.KEY, self._read_user_settings(claude_home))
            self.assertEqual(result["conflicts"], [])

    def test_missing_file_is_not_created(self):
        # A key-only file would hide Claude's "restore from backup" notice on its next start.
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp)
            result = self._install(active_root, claude_home)
            self.assertFalse(target.exists())
            self.assertFalse((claude_home / ".claude.json.lock").exists())
            self.assertNotIn(self.KEY, result["managed_values"])
            self.assertTrue(any("does not exist yet" in line for line in result["report_lines"]))
            target.write_text(json.dumps({"x": 1}), encoding="utf-8")
            self._install(active_root, claude_home)
            self.assertIs(json.loads(target.read_text())[self.KEY], False)

    def test_new_value_keeps_the_file_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            for mode in (0o600, 0o644):
                target.write_text(json.dumps({"x": 1}), encoding="utf-8")
                target.chmod(mode)
                self._install(active_root, claude_home)
                self.assertEqual(target.stat().st_mode & 0o777, mode)

    def test_held_claude_lock_is_waited_for_then_skipped_and_never_broken(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            lock = claude_home / ".claude.json.lock"
            lock.mkdir()
            before = target.read_bytes()
            with mock.patch.object(claude_settings_config, "_LOCK_WAIT_SECONDS", 0.15):
                result = self._install(active_root, claude_home)
                self.assertFalse(claude_settings_config.release_left_arrow_default(target))
            self.assertEqual(target.read_bytes(), before)
            self.assertTrue(lock.is_dir())  # Hearting never removes a lock it did not take
            self.assertNotIn(self.KEY, result["managed_values"])
            self.assertTrue(any("being saved by Claude" in line for line in result["report_lines"]))
            self.assertEqual(result["conflicts"], [])
            # destructive-ok: reason=free the fixture lock the test created; boundary=the empty .claude.json.lock directory inside this TemporaryDirectory
            lock.rmdir()
            self._install(active_root, claude_home)  # the next install tries again
            self.assertIs(json.loads(target.read_text())[self.KEY], False)

    def test_lock_released_while_waiting_lets_the_write_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            lock = claude_home / ".claude.json.lock"
            lock.mkdir()
            # destructive-ok: reason=free the fixture lock the test created; boundary=the empty .claude.json.lock directory inside this TemporaryDirectory
            timer = threading.Timer(0.2, lock.rmdir)
            timer.start()
            self.addCleanup(timer.cancel)
            result = self._install(active_root, claude_home)
            timer.join()
            self.assertIs(json.loads(target.read_text())[self.KEY], False)
            self.assertIs(result["managed_values"][self.KEY], False)
            self.assertFalse(lock.exists())

    def test_lock_is_taken_while_writing_and_always_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            lock = claude_home / ".claude.json.lock"
            seen = []
            import safe_fs
            real = safe_fs.atomic_write_bytes

            def spy(auth, *args, **kwargs):
                if auth.target.name == ".claude.json":
                    seen.append(lock.is_dir())
                return real(auth, *args, **kwargs)

            with mock.patch.object(safe_fs, "atomic_write_bytes", spy):
                self._install(active_root, claude_home)
            self.assertEqual(seen, [True])
            self.assertFalse(lock.exists())
            # An exception inside the held section (write refused) still releases it.
            target.write_text(json.dumps({"x": 1}), encoding="utf-8")
            with mock.patch.object(safe_fs, "atomic_write_bytes", side_effect=OSError("disk full")):
                result = self._install(active_root, claude_home)
            self.assertFalse(lock.exists())
            self.assertTrue(any("disk full" in line for line in result["report_lines"]))
            self.assertEqual(json.loads(target.read_text()), {"x": 1})
            # So does a termination signal turned into SystemExit, and Ctrl-C.
            for exc in (SystemExit(143), KeyboardInterrupt()):
                with mock.patch.object(safe_fs, "atomic_write_bytes", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        self._install(active_root, claude_home)
                self.assertFalse(lock.exists())

    def test_sigterm_during_the_held_section_releases_the_lock(self):
        import signal
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / ".claude.json"
            target.write_text("{}", encoding="utf-8")
            previous = signal.getsignal(signal.SIGTERM)
            with self.assertRaises(SystemExit):
                with claude_settings_config._claude_config_lock(target):
                    self.assertTrue((Path(tmp) / ".claude.json.lock").is_dir())
                    os.kill(os.getpid(), signal.SIGTERM)
            self.assertFalse((Path(tmp) / ".claude.json.lock").exists())
            self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_another_users_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            before = target.read_bytes()
            with mock.patch.object(claude_settings_config.os, "geteuid", return_value=os.geteuid() + 1):
                result = self._install(active_root, claude_home)
            self.assertEqual(target.read_bytes(), before)
            self.assertTrue(any("belongs to another user" in line for line in result["report_lines"]))
            self.assertFalse((claude_home / ".claude.json.lock").exists())

    def test_out_of_range_number_is_not_rewritten_as_infinity(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp)
            target.write_text('{"cost": 1e400, "x": 1}', encoding="utf-8")
            before = target.read_bytes()
            result = self._install(active_root, claude_home)
            self.assertEqual(target.read_bytes(), before)
            self.assertNotIn(self.KEY, result["managed_values"])
            self.assertTrue(any("skipped" in line for line in result["report_lines"]))
            self.assertFalse((claude_home / ".claude.json.lock").exists())
            # The same for the uninstall rewrite: left as it is, no Infinity.
            target.write_text('{"cost": 1e400, "%s": false}' % self.KEY, encoding="utf-8")
            before = target.read_bytes()
            self.assertFalse(claude_settings_config.release_left_arrow_default(target))
            self.assertEqual(target.read_bytes(), before)

    def test_user_value_is_never_overwritten_and_not_owned(self):
        for user_value in (True, False):
            with self.subTest(user_value=user_value), tempfile.TemporaryDirectory() as tmp:
                active_root, claude_home, target = self._setup(tmp, {self.KEY: user_value, "x": 1})
                before = target.read_bytes()
                result = self._install(active_root, claude_home)
                self.assertEqual(target.read_bytes(), before)
                self.assertNotIn(self.KEY, result["managed_values"])
                self.assertEqual(result["conflicts"], [])
                self.assertFalse([line for line in result["report_lines"] if self.KEY in line])

    def test_rerun_is_identical_and_keeps_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            first = self._install(active_root, claude_home)
            written = target.read_bytes()
            previous = {"managed_config": {"claude_hooks": first["managed_hooks"],
                                           "claude_values": first["managed_values"]}}
            second = self._install(active_root, claude_home, previous)
            self.assertEqual(target.read_bytes(), written)
            self.assertIs(second["managed_values"][self.KEY], False)
            self.assertFalse([line for line in second["report_lines"] if self.KEY in line])

    def test_user_flip_to_true_survives_next_install_and_drops_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            first = self._install(active_root, claude_home)
            data = json.loads(target.read_text())
            data[self.KEY] = True
            target.write_text(json.dumps(data), encoding="utf-8")
            previous = {"managed_config": {"claude_hooks": first["managed_hooks"],
                                           "claude_values": first["managed_values"]}}
            second = self._install(active_root, claude_home, previous)
            self.assertIs(json.loads(target.read_text())[self.KEY], True)
            self.assertNotIn(self.KEY, second["managed_values"])
            # Later uninstall leaves the user's value alone.
            self.assertNotIn(str(target), self._uninstall(claude_home, second["managed_values"]))
            self.assertIs(json.loads(target.read_text())[self.KEY], True)

    def test_uninstall_removes_only_the_value_it_wrote(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            first = self._install(active_root, claude_home)
            restored = self._uninstall(claude_home, first["managed_values"])
            self.assertIn(str(target), restored)
            self.assertEqual(json.loads(target.read_text()), {"x": 1})

    def test_uninstall_keeps_a_value_the_user_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp, {"x": 1})
            first = self._install(active_root, claude_home)
            target.write_text(json.dumps({"x": 1, self.KEY: True}), encoding="utf-8")
            self.assertNotIn(str(target), self._uninstall(claude_home, first["managed_values"]))
            self.assertIs(json.loads(target.read_text())[self.KEY], True)

    def test_unreadable_global_config_is_reported_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp)
            target.write_text("{not json", encoding="utf-8")
            result = self._install(active_root, claude_home)
            self.assertEqual(target.read_text(), "{not json")
            self.assertNotIn(self.KEY, result["managed_values"])
            self.assertTrue(any("skipped" in line for line in result["report_lines"]))
            self.assertEqual(result["conflicts"], [])

    def test_health_has_no_row_for_the_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_root, claude_home, target = self._setup(tmp)
            self._write_user_settings(claude_home, {"hooks": HOOKS, "statusLine": STATUS_LINE,
                                                    "autoMemoryEnabled": False})
            statusline = claude_home / "statusline.sh"
            statusline.write_text("#!/bin/sh\n", encoding="utf-8")
            statusline.chmod(0o755)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
                self.assertEqual(runtime_activation._claude_settings_health(active_root), (False, []))


class ClaudeHookRootHealthTests(unittest.TestCase):
    def _source(self, root: Path) -> tuple[Path, dict]:
        active_root = root / "source"
        (active_root / "adapters/claude").mkdir(parents=True)
        config_root = "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
        hooks = {
            "SessionStart": [{"matcher": "*", "hooks": [
                {"type": "command", "command": f'sh "{config_root}/hooks/run-hook.sh" exec probe.py'},
                {"type": "command", "command": f'sh -c \'exec python3 "{config_root}/tools/memory/mem.py" inject --hook\''},
            ]}],
            "Stop": [{"matcher": "*", "hooks": [
                {"type": "command", "command": f'bash "{config_root}/hooks/herdr-agent-state.sh" session'},
            ]}],
        }
        source = {
            "hooks": hooks,
            "statusLine": STATUS_LINE,
            "autoMemoryEnabled": False,
            "env": {key: "" for key in runtime_activation.CLAUDE_MANAGED_ENV_KEYS},
        }
        (active_root / "adapters/claude/settings.json").write_text(
            json.dumps(source), encoding="utf-8"
        )
        return active_root, source

    @staticmethod
    def _files(home: Path) -> list[Path]:
        paths = [
            home / "hooks/run-hook.sh",
            home / "tools/memory/mem.py",
            home / "hooks/herdr-agent-state.sh",
            home / "statusline.sh",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n", encoding="utf-8")
            if path.name == "statusline.sh":
                path.chmod(0o755)
        return paths

    def test_health_checks_custom_config_root_with_spaces_and_missing_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            active_root, source = self._source(root)
            custom_home = root / "custom config home"
            settings_path = custom_home / "settings.json"
            settings_path.parent.mkdir(parents=True)
            (custom_home / "hooks").mkdir()
            (custom_home / "tools/memory").mkdir(parents=True)
            files = self._files(custom_home)
            settings_path.write_text(json.dumps({
                **source,
                "hooks": source["hooks"],
            }), encoding="utf-8")
            default_home = root / "default home"
            with fixture_env.patched_environment(root, HERE.parents[1]), \
                    mock.patch.dict(os.environ, {
                        "HOME": str(default_home),
                        "ZDOTDIR": str(default_home),
                        "CLAUDE_CONFIG_DIR": str(custom_home),
                    }), \
                    mock.patch.object(runtime_activation, "_config_path", return_value=settings_path):
                self.assertEqual(runtime_activation._claude_settings_health(active_root), (False, []))
                for path in files:
                    before = path.read_bytes()
                    # destructive-ok: reason=simulate one missing managed hook target for health detection; boundary=one item returned by _files under custom_home in this TemporaryDirectory
                    path.unlink()
                    self.assertTrue(runtime_activation._claude_settings_health(active_root)[0], path)
                    path.write_bytes(before)

    def test_default_home_fallback_health_accepts_old_command_spelling(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            active_root, source = self._source(root)
            home = root / "default home"
            claude_home = home / ".claude"
            self._files(claude_home)
            old_hooks = json.loads(json.dumps(source["hooks"]))
            for groups in old_hooks.values():
                for group in groups:
                    for hook in group["hooks"]:
                        hook["command"] = hook["command"].replace(
                            "${CLAUDE_CONFIG_DIR:-$HOME/.claude}", "$HOME/.claude"
                        )
            settings_path = claude_home / "settings.json"
            settings_path.write_text(json.dumps({**source, "hooks": old_hooks}), encoding="utf-8")
            with fixture_env.patched_environment(root, HERE.parents[1]), \
                    mock.patch.dict(os.environ, {
                        "HOME": str(home),
                        "ZDOTDIR": str(home),
                        "CLAUDE_CONFIG_DIR": "",
                    }), \
                    mock.patch.object(runtime_activation, "_config_path", return_value=settings_path):
                self.assertEqual(runtime_activation._claude_settings_health(active_root), (False, []))


class RetiredHookMigrationTests(unittest.TestCase):
    def setUp(self):
        # These cases isolate retirement and the statusLine/autoMemoryEnabled merge; the
        # identity env keys the shipped settings now manage are covered in
        # runtime_activation.test.py (ClaudeManagedEnvTest).
        patcher = mock.patch.object(runtime_activation, "CLAUDE_MANAGED_ENV_KEYS", ())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_upgrade_retires_only_owned_startup_probes_in_claude_and_codex(self):
        from drivers import claude, codex
        for runtime, driver, filename in (("claude", claude, "settings.json"), ("codex", codex, "hooks.json")):
            with self.subTest(runtime=runtime), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                commands = [
                    'sh "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/run-hook.sh" local-evidence-inject',
                    'python3 "$AGENT_HOME/hooks/dispatch-session-sweep.py"',
                    'bash "$HOME/.claude/hooks/local-evidence-inject.sh"',
                    'sh "$root/adapters/codex/hooks/run-hook.sh" dispatch-session-sweep',
                ]
                owned = [{"type": "command", "command": c} for c in commands]
                user = {"type": "command", "command": "bash /user/hooks/local-evidence-inject.sh"}
                source = {"custom": "keep", "hooks": {
                    "SessionStart": [{"matcher": "*", "hooks": owned + [user]}],
                    "UserPromptSubmit": [{"hooks": owned + [user]}],
                }}
                path = home / filename
                path.write_text(json.dumps(source))
                with mock.patch.object(driver.paths, "runtime_home", return_value=home), \
                     mock.patch.object(driver.projector, "plan", return_value={runtime: []}):
                    before = path.read_bytes()
                    driver.install(dry_run=True)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertFalse(driver.install()["blocked"])
                    result = json.loads(path.read_text())
                    self.assertEqual(result["hooks"]["SessionStart"][0]["hooks"],
                                     owned + [user] if runtime == "claude" else [user])
                    self.assertEqual(result["hooks"]["UserPromptSubmit"], source["hooks"]["UserPromptSubmit"])
                    self.assertEqual(result["custom"], "keep")
                    once = path.read_bytes()
                    driver.install()
                    self.assertEqual(path.read_bytes(), once)

    def test_copy_once_upgrade_without_activation_manifest_retires_startup_only(self):
        helper = ClaudeManagedSettingsTests()
        with tempfile.TemporaryDirectory() as tmp:
            source, home = helper._fixture(tmp)
            command = {"type": "command", "command":
                       'sh "$HOME/.claude/hooks/run-hook.sh" python3 dispatch-session-sweep.py'}
            helper._write_user_settings(home, {"theme": "keep", "hooks": {
                "SessionStart": [{"hooks": [command]}],
                "UserPromptSubmit": [{"hooks": [command]}]}})
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}):
                runtime_activation._merge_claude_settings(source, None)
            result = helper._read_user_settings(home)
            self.assertIn(command, [h for g in result["hooks"]["SessionStart"] for h in g["hooks"]])
            self.assertEqual(result["hooks"]["UserPromptSubmit"], [{"hooks": [command]}])
            self.assertEqual(result["theme"], "keep")

    def test_upgrade_prunes_every_retired_hook_and_preserves_user_settings(self):
        import claude_settings_config as settings
        from drivers import claude, codex
        for runtime, driver, filename in (("claude", claude, "settings.json"), ("codex", codex, "hooks.json")):
            with self.subTest(runtime=runtime), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                if runtime == "claude":
                    commands = [f'sh "$HOME/.claude/hooks/{name}"' for name in settings._RETIRED_HOOKS]
                    commands.append('"$HOME/.claude/hooks/worker-state-compact.py" guard-write')
                else:
                    commands = ['sh "$root/adapters/codex/hooks/run-hook.sh" pretooluse-write-guard.py']
                user = {"type": "command", "command": "sh /user/hooks/git-state-guard.sh"}
                observer = {"type": "command", "command": 'sh "$HOME/.claude/hooks/spec-read-marker.sh"'}
                data = {"permissions": {"defaultMode": "user-choice"}, "custom": [1, 2], "hooks": {
                    "PreToolUse": [{"matcher": "*", "timeout": 99, "hooks": [
                        *({"type": "command", "command": c} for c in commands), user]}],
                    "PostToolUse": [{"hooks": [observer]}]}}
                path = home / filename
                path.write_text(json.dumps(data))
                entries = [] if runtime == "claude" else [{"action": "symlink", "source": str(home / "source-hooks.json"), "dest": str(path)}]
                with mock.patch.object(driver.paths, "runtime_home", return_value=home), mock.patch.object(driver.projector, "plan", return_value={runtime: entries}):
                    before = path.read_bytes()
                    driver.install(dry_run=True)
                    self.assertEqual(path.read_bytes(), before)
                    result = driver.install()
                    self.assertFalse(result["blocked"], result)
                    updated = json.loads(path.read_text())
                    self.assertEqual(updated["hooks"]["PreToolUse"][0]["hooks"],
                                     data["hooks"]["PreToolUse"][0]["hooks"] if runtime == "claude" else [user])
                    self.assertEqual(updated["hooks"]["PostToolUse"], data["hooks"]["PostToolUse"])
                    self.assertEqual(updated["permissions"], data["permissions"])
                    self.assertEqual(updated["custom"], data["custom"])
                    once = path.read_bytes()
                    driver.install()
                    self.assertEqual(path.read_bytes(), once)

    def test_activation_without_old_manifest_removes_retired_hook(self):
        helper = ClaudeManagedSettingsTests()
        with tempfile.TemporaryDirectory() as tmp:
            source, home = helper._fixture(tmp)
            user_hook = {"type": "command", "command": "echo user"}
            helper._write_user_settings(home, {"hooks": {"PreToolUse": [{"hooks": [
                {"type": "command", "command": 'sh "$HOME/.claude/hooks/artifact-guard.sh"'}, user_hook]}]}})
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}):
                runtime_activation._merge_claude_settings(source, None)
            self.assertEqual(len(helper._read_user_settings(home)["hooks"]["PreToolUse"][0]["hooks"]), 2)

    def test_retired_commands_cover_both_config_root_spellings_and_preserve_foreign(self):
        import claude_settings_config as settings
        old_root = "$HOME/.claude/hooks/"
        new_root = "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/"
        user_hook = {"type": "command", "command": "/home/user/hooks/core-first-guard.sh"}
        live_hook = {"type": "command", "command": f'sh "{new_root}spec-read-marker.sh"'}
        data = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [
            {"type": "command", "command": f'sh "{old_root}core-first-guard.sh"'},
            {"type": "command", "command": f'sh "{new_root}core-first-guard.sh"'},
            user_hook,
            live_hook,
        ]}]}}
        self.assertTrue(settings.remove_retired_hooks(data))
        self.assertEqual(data["hooks"]["PreToolUse"][0]["hooks"], [user_hook, live_hook])

    def test_retired_guard_called_through_the_harness_root_is_pruned(self):
        # Settings that reached a guard through the runtime-home `hearting`
        # projection, the managed `current` pointer, or a release directory
        # still name an owned file after the guard is retired; a missing script
        # there exits 2, which Claude reads as a block on every Edit/Write.
        import claude_settings_config as settings
        owned = [
            'sh "$HOME/.claude/hearting/hooks/core-first-guard.sh"',
            'sh "$HOME/.claude/hearting/hooks/core-read-marker.sh"',
            'sh "$HOME/hearting/hooks/git-state-guard.sh"',
            'sh "$HOME/.local/share/hearting/current/hooks/artifact-guard.sh"',
            'sh "/home/u/.local/share/hearting/releases/v2.150.0/hooks/spec-skill-gate.sh"',
        ]
        user = [
            {"type": "command", "command": 'sh "$HOME/scripts/core-first-guard.sh"'},
            {"type": "command", "command": 'sh "$HOME/.claude/hearting/hooks/herdr-agent-state.sh" idle'},
        ]
        data = {"hooks": {"PreToolUse": [{"matcher": "Edit|Write|MultiEdit", "hooks": [
            *({"type": "command", "command": c} for c in owned), *user]}]}}
        self.assertTrue(settings.remove_retired_hooks(data))
        self.assertEqual(data["hooks"]["PreToolUse"][0]["hooks"], user)

OLD_MEM_SYNC = (
    "sh -c 'if [ \"${AGENT_SESSION_ROLE:-}\" = worker ] || [ \"${AGENT_DISPATCH_CHILD:-}\" = 1 ] "
    "|| [ -n \"${AGENT_DISPATCH_DEPTH:-}\" ] || [ -n \"${OPENCODE_DISPATCH_SLUG:-}\" ] "
    "|| [ \"${FLEET_TITLE_REFRESH:-}\" = 1 ] || [ \"${MEM_DISTILL:-}\" = 1 ]; then exit 0; fi; "
    "exec python3 \"$HOME/.claude/tools/memory/mem.py\" sync --json >/dev/null'"
)
FLEET_END = 'sh "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/run-hook.sh" python3 fleet-interaction-state.py clear'
HERDR_END = 'sh "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/hooks/run-hook.sh" bash herdr-agent-state.sh release'


class SessionEndMemorySyncRetirementTests(unittest.TestCase):
    """D-82: the managed SessionEnd `mem.py sync` leaves installed settings, nothing else does."""
    def setUp(self):
        # These cases isolate retirement and the statusLine/autoMemoryEnabled merge; the
        # identity env keys the shipped settings now manage are covered in
        # runtime_activation.test.py (ClaudeManagedEnvTest).
        patcher = mock.patch.object(runtime_activation, "CLAUDE_MANAGED_ENV_KEYS", ())
        patcher.start()
        self.addCleanup(patcher.stop)


    @staticmethod
    def _group(command, timeout=10):
        return {"matcher": "*", "hooks": [{"type": "command", "command": command, "timeout": timeout}]}

    def _installed(self, extra=()):
        return {"hooks": {"SessionEnd": [
            self._group(FLEET_END), self._group(HERDR_END), self._group(OLD_MEM_SYNC, 120), *extra]}}

    def _commands(self, data):
        return [h["command"] for g in data["hooks"]["SessionEnd"] for h in g["hooks"]]

    def _source(self, tmp):
        helper = ClaudeManagedSettingsTests()
        active_root, claude_home = helper._fixture(tmp)
        settings_path = active_root / "adapters" / "claude" / "settings.json"
        source = json.loads(settings_path.read_text(encoding="utf-8"))
        source["hooks"] = {"SessionEnd": [self._group(FLEET_END), self._group(HERDR_END)]}
        settings_path.write_text(json.dumps(source), encoding="utf-8")
        return helper, active_root, claude_home

    def test_install_with_an_old_manifest_retires_only_the_managed_sync(self):
        user_end = {"matcher": "*", "hooks": [{"type": "command", "command": "echo user-end"}]}
        user_sync = self._group('python3 "$HOME/bin/my-own-mem.py" sync')
        with tempfile.TemporaryDirectory() as tmp:
            helper, source, home = self._source(tmp)
            helper._write_user_settings(home, self._installed([user_end, user_sync]))
            previous = {"managed_config": {"claude_hooks": {"SessionEnd": [
                self._group(FLEET_END), self._group(HERDR_END), self._group(OLD_MEM_SYNC, 120)]}}}
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}):
                runtime_activation._merge_claude_settings(source, previous)
            self.assertCountEqual(
                self._commands(helper._read_user_settings(home)),
                [FLEET_END, HERDR_END, "echo user-end", 'python3 "$HOME/bin/my-own-mem.py" sync'],
            )

    def test_install_without_a_manifest_retires_only_the_managed_sync(self):
        user_end = {"matcher": "*", "hooks": [{"type": "command", "command": "echo user-end"}]}
        # A user's own hook that merely looks alike: other path, no worker guard, other verb.
        lookalikes = [
            self._group('python3 "$HOME/.claude/tools/memory/mem.py" sync --json'),
            self._group("sh -c 'exec python3 \"$HOME/.claude/tools/memory/mem.py\" sync --json'"),
            self._group(OLD_MEM_SYNC.replace("sync --json", "inject --hook")),
            self._group(OLD_MEM_SYNC.replace("$HOME/.claude/tools", "$HOME/mine")),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            helper, source, home = self._source(tmp)
            helper._write_user_settings(home, self._installed([user_end, *lookalikes]))
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}):
                runtime_activation._merge_claude_settings(source, None)
            got = self._commands(helper._read_user_settings(home))
            self.assertIn(OLD_MEM_SYNC, got)
            self.assertEqual(got.count(FLEET_END), 1)
            self.assertEqual(got.count(HERDR_END), 1)
            self.assertEqual(len(got), 1 + 1 + 1 + 1 + len(lookalikes), got)
            self.assertIn("echo user-end", got)
            for group in lookalikes:
                self.assertIn(group["hooks"][0]["command"], got)

    def test_older_spellings_of_the_managed_sync_are_retired_too(self):
        older = OLD_MEM_SYNC.replace(" >/dev/null", "").replace("exec python3", "exec env MEM_DUMP_PUSH=1 python3")
        data = {"hooks": {"SessionEnd": [self._group(older)]}}
        import claude_settings_config as settings
        self.assertTrue(settings.remove_retired_hooks(data))
        self.assertNotIn("SessionEnd", data["hooks"])

    def test_the_sync_command_is_only_retired_under_session_end(self):
        data = {"hooks": {"Stop": [self._group(OLD_MEM_SYNC)]}}
        import claude_settings_config as settings
        self.assertFalse(settings.remove_retired_hooks(data))
        self.assertEqual(self._commands({"hooks": {"SessionEnd": data["hooks"]["Stop"]}}), [OLD_MEM_SYNC])

    def test_the_shipped_template_moves_herdr_to_session_start_and_keeps_fleet(self):
        template = json.loads((HERE.parents[1] / "adapters/claude/settings.json").read_text(encoding="utf-8"))
        commands = self._commands(template)
        self.assertEqual(commands, [FLEET_END])
        self.assertFalse([c for c in commands if "mem.py" in c])
        start = [hook["command"] for group in template["hooks"]["SessionStart"]
                 for hook in group.get("hooks", [])]
        self.assertEqual(start.count(runtime_activation.herdr_integration.CLAUDE_SESSION_COMMAND), 1)


if __name__ == "__main__":
    unittest.main()
