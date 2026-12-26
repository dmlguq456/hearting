#!/usr/bin/env python3
"""Isolated user-owned model edits and the installed installer CLI surface."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import os
import re
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import json
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "utilities"))
import installer
import fixture_env
import model_settings as settings
import model_config
import model_profile
import safe_fs


def staggered_opencode_edit(first, journal_ready, second_at_lock):
    import runtime_activation

    write_journal = runtime_activation._write_journal
    enter_locks = safe_fs.TargetLocks.__enter__

    def pause_after_journal(path, runtime, status, records):
        write_journal(path, runtime, status, records)
        if status == "applying" and not journal_ready.is_set():
            journal_ready.set()
            if not second_at_lock.wait(120):
                raise TimeoutError("second writer did not reach the installation locks")

    def enter_after_journal(locks):
        second_at_lock.set()
        return enter_locks(locks)

    if first:
        with mock.patch.object(runtime_activation, "_write_journal", pause_after_journal):
            settings.set_model("opencode", "profile/balanced", "example/next@high", source_root=ROOT)
    else:
        try:
            with mock.patch.object(safe_fs.TargetLocks, "__enter__", enter_after_journal):
                settings.set_model("opencode", "profile/deep", "off", source_root=ROOT)
        finally:
            second_at_lock.set()


class ModelSettingsCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="model-settings-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = fixture_env.build_environment(self.root, ROOT)
        fixture_env.prepare_environment(self.env)
        self.home = Path(self.env["HOME"])
        self.state = Path(self.env["XDG_STATE_HOME"])
        self.env_patch = mock.patch.dict(os.environ, self.env, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def user_path(self, adapter, runtime=None):
        return model_config.user_path(adapter, runtime=runtime, environ=self.env)

    def run_cli(self, *args):
        launcher = self.root / "bin" / "hearting"
        launcher.parent.mkdir(exist_ok=True)
        if not launcher.exists():
            launcher.symlink_to(ROOT / "tools/install/harness.sh")
        env = dict(os.environ)
        result = subprocess.run([str(launcher), "model", "set", *args], env=env,
                                text=True, capture_output=True, timeout=10)
        return result.returncode, result.stdout + result.stderr

    def run_cli_v1(self, *args):
        """CLI edits whose subject is not the V2 variant catalog."""
        with mock.patch.dict(os.environ, {"OPENCODE_RUNTIME_VERSION": "1.19.0"}):
            return self.run_cli(*args)

    def run_get_cli(self, *args):
        launcher = self.root / "bin" / "hearting"
        launcher.parent.mkdir(exist_ok=True)
        if not launcher.exists():
            launcher.symlink_to(ROOT / "tools/install/harness.sh")
        result = subprocess.run([str(launcher), "model", "get", *args, "--json"],
                                env=dict(os.environ), text=True, capture_output=True, timeout=10)
        return result.returncode, result.stdout + result.stderr

    def test_opencode_profile_off_excludes_dispatch_and_reenables_the_profile(self):
        from dispatch_capacity_evidence import model_hold

        runtime = self.user_path("opencode").parent.parent
        cleared = settings.set_model("opencode", "profile/balanced-deep", "off",
                                     runtime=runtime, dry_run=True)
        self.assertEqual(cleared["status"], "planned")
        self.assertIsNone(cleared["new_model"])
        self.assertFalse(self.user_path("opencode").exists())

        settings.set_model("opencode", "profile/balanced-deep", "off", runtime=runtime)
        values = model_config.parse_config(self.user_path("opencode"))
        self.assertEqual(values["CFG_MODEL_PROFILE_BALANCED_DEEP"], "off")
        self.assertEqual(values["CFG_MODEL_PROFILE_DEEP"], "off")
        with self.assertRaisesRegex(model_profile.ProfileNotSet, "balanced-deep"):
            model_profile.resolve_profile_values("opencode", values, "balanced-deep")
        with mock.patch("opencode_runtime.automatic_candidates") as candidates:
            self.assertEqual(model_hold("opencode", "balanced-deep", env=self.env),
                             "limited(profile-not-set)")
            candidates.assert_not_called()

        before = self.user_path("opencode").read_bytes()
        with self.assertRaises(settings.ModelSettingsUsageError):
            settings.set_model("opencode", "profile/light", "off", runtime=runtime)
        self.assertEqual(self.user_path("opencode").read_bytes(), before)

        restored = settings.set_model("opencode", "profile/balanced-deep",
                                      "example/next@high", runtime=runtime)
        self.assertEqual(restored["new_model"], "example/next")
        self.assertEqual(model_profile.resolve_runtime_profile(
            "opencode", "balanced-deep", runtime=runtime)[0]["model"], "example/next")

    def test_opencode_model_edit_refreshes_installed_native_agents(self):
        import runtime_activation

        runtime = self.user_path("opencode").parent.parent
        runtime_activation.activate("opencode", "linked", str(ROOT))
        agent = runtime / "agents/general-purpose.md"
        deep = runtime / "agents/deep.md"
        self.assertTrue(agent.is_file())
        self.assertFalse(deep.exists())
        settings.set_model("opencode", "profile/deep", "example/deep@high", runtime=runtime)
        self.assertTrue(deep.is_file())

        settings.set_model("opencode", "profile/balanced", "example/next@high", runtime=runtime)
        self.assertIn("model: example/next", agent.read_text())
        settings.set_model("opencode", "profile/deep", "off", runtime=runtime)
        self.assertFalse(deep.exists())
        self.assertEqual(runtime_activation.status("opencode")["freshness"], "fresh")

    def test_concurrent_opencode_edits_keep_installed_agents_fresh(self):
        self.check_staggered_edits("linked")

    def check_staggered_edits(self, mode):
        import multiprocessing
        import runtime_activation

        runtime_activation.activate("opencode", mode, str(ROOT))
        ctx = multiprocessing.get_context("spawn")
        journal_ready, second_at_lock = ctx.Event(), ctx.Event()
        writers = []
        try:
            for first in (True, False):
                writer = ctx.Process(target=staggered_opencode_edit,
                                     args=(first, journal_ready, second_at_lock))
                writer.start()
                writers.append(writer)
                if first:
                    self.assertTrue(journal_ready.wait(120), "first writer did not publish its journal")
            for writer in writers:
                writer.join(180)
            self.assertEqual([writer.exitcode for writer in writers], [0, 0])
        finally:
            second_at_lock.set()
            for writer in writers:
                if writer.is_alive():
                    writer.terminate()
                writer.join()
        transactions = runtime_activation.paths.harness_state_dir("opencode", "global") / "transactions"
        self.assertFalse(list(transactions.glob("*")))
        agents = self.user_path("opencode").parent.parent / "agents"
        self.assertFalse((agents / "deep.md").exists())
        self.assertIn("model: example/next", (agents / "general-purpose.md").read_text())
        self.assertEqual(runtime_activation.status("opencode")["freshness"], "fresh")
        runtime_activation.refresh("opencode")
        self.assertEqual(runtime_activation.status("opencode")["freshness"], "fresh")

    def test_general_purpose_changes_only_the_native_agent_profile(self):
        key = "CFG_NATIVE_AGENT_CATALOG"
        for adapter in model_config.ADAPTERS:
            with self.subTest(adapter=adapter):
                path = self.user_path(adapter)
                path.parent.mkdir(parents=True, exist_ok=True)
                seed = model_config.shipped_path(adapter).read_text()
                custom = 'light:light  general-purpose:deep   custom:light'
                original = settings.edit_text(seed, {key: custom}).replace(
                    f"{key}=", f"# local catalog\n{key}=").replace("\n", "\r\n").encode()
                path.write_bytes(original)
                args = (adapter, "agent/general-purpose", "balanced")
                rc, output = self.run_cli(*args, "--dry-run", "--json")
                self.assertEqual(rc, 0, output)
                plan = json.loads(output)
                self.assertEqual((plan["old_profile"], plan["new_profile"], plan["changed_keys"]),
                                 ("deep", "balanced", [key]))
                self.assertIn("agent/general-purpose deep -> balanced", plan["lines"][0])
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(list(path.parent.glob("*.bak*")), [])
                rc, output = self.run_cli(*args, "--json")
                self.assertEqual(rc, 0, output)
                saved = json.loads(output)
                self.assertEqual(Path(saved["backup"]).read_bytes(), original)
                self.assertEqual(path.read_bytes(), original.replace(b"general-purpose:deep", b"general-purpose:balanced"))
                rc, output = self.run_cli(*args, "--json")
                self.assertEqual(rc, 0, output)
                self.assertEqual(json.loads(output)["status"], "unchanged")
                self.assertEqual(len(list(path.parent.glob("*.bak*"))), 1)

    def test_general_purpose_rejects_model_names_budgets_marks_and_top_before_writing(self):
        for value in ("top", "not-a-grade", "balanced@high", "keep", "follow"):
            with self.subTest(value=value):
                rc, output = self.run_cli("claude", "agent/general-purpose", value)
                self.assertEqual(rc, installer.EXIT_USAGE, output)
                self.assertFalse(self.user_path("claude").exists())

    def test_general_purpose_explicitly_adds_a_missing_entry_and_uses_a_missing_files_seed(self):
        path = self.user_path("codex")
        rc, output = self.run_cli("codex", "agent/general-purpose", "light", "--dry-run")
        self.assertEqual(rc, 0, output)
        self.assertFalse(path.exists())
        rc, output = self.run_cli("codex", "agent/general-purpose", "light")
        self.assertEqual(rc, 0, output)
        self.assertIn("general-purpose:light", model_config.parse_config(path)["CFG_NATIVE_AGENT_CATALOG"].split())
        path.write_text(settings.edit_text(path.read_text(), {"CFG_NATIVE_AGENT_CATALOG": "custom:deep"}))
        rc, output = self.run_cli("codex", "agent/general-purpose", "balanced", "--json")
        self.assertEqual(rc, 0, output)
        self.assertIsNone(json.loads(output)["old_profile"])
        self.assertEqual(model_config.parse_config(path)["CFG_NATIVE_AGENT_CATALOG"],
                         "custom:deep general-purpose:balanced")

    def test_context_window_set_get_and_legacy_file_bytes(self):
        import json
        for adapter in model_config.ADAPTERS:
            with self.subTest(adapter=adapter):
                path = self.user_path(adapter)
                path.parent.mkdir(parents=True, exist_ok=True)
                shipped = model_config.shipped_path(adapter).read_bytes()
                legacy = b"".join(line for line in shipped.splitlines(keepends=True)
                                   if not line.startswith(b"CFG_MODEL_CONTEXT_WINDOW="))
                path.write_bytes(legacy)
                before = model_config.parse_config(path)

                code, output = self.run_cli(adapter, "context-window", "800000", "--json")
                self.assertEqual(code, 0, output)
                result = json.loads(output)
                self.assertEqual(result["status"], "changed")
                self.assertEqual(result["changed_keys"], ["CFG_MODEL_CONTEXT_WINDOW"])
                self.assertEqual(Path(result["backup"]).read_bytes(), legacy)
                after = model_config.parse_config(path)
                self.assertEqual(after["CFG_MODEL_CONTEXT_WINDOW"], "800000")
                for key, value in before.items():
                    self.assertEqual(after[key], value, key)

                code, output = self.run_get_cli(adapter, "context-window")
                self.assertEqual(code, 0, output)
                query = json.loads(output)
                self.assertEqual(query["operation"], "model-context-window-get")
                self.assertEqual(query["context_window"], "800000")
                self.assertEqual(query["provenance"], "configured")
                self.assertEqual(query["source"], "user")
                self.assertFalse(query["measured_effective_capacity"])

                code, output = self.run_cli(adapter, "context-window", "0800000", "--json")
                self.assertEqual(code, 0, output)
                self.assertEqual(json.loads(output)["status"], "unchanged")

    def test_context_window_invalid_values_and_old_file_query_do_not_mutate(self):
        import json
        path = self.user_path("codex")
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = b"".join(line for line in model_config.shipped_path("codex").read_bytes().splitlines(keepends=True)
                           if not line.startswith(b"CFG_MODEL_CONTEXT_WINDOW="))
        path.write_bytes(legacy)
        for invalid in ("800k", "+800000", "99999", "1000001", "800000.0"):
            before = path.read_bytes()
            code, output = self.run_cli("codex", "context-window", invalid, "--json")
            self.assertEqual(code, 64, output)
            self.assertEqual(json.loads(output)["status"], "invalid-arguments")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.glob("models.conf.bak*")), [])

        code, output = self.run_get_cli("codex", "context-window")
        self.assertEqual(code, 0, output)
        query = json.loads(output)
        self.assertEqual(query["source"], "user")
        self.assertEqual(query["provenance"], "default")
        self.assertEqual(query["context_window"], "800000")

    def test_all_harness_tier_edits_preserve_budget_and_exact_backup(self):
        for adapter in model_config.ADAPTERS:
            with self.subTest(adapter=adapter):
                before = (model_config.shipped_path(adapter).read_bytes())
                home = model_config.runtime_home(adapter, environ=self.env)
                path = model_config.user_path(adapter, runtime=home)
                path.parent.mkdir(parents=True)
                path.write_bytes(before)
                target = "balanced-deep" if adapter == "opencode" else "deep"
                code, output = self.run_cli(adapter, "tier/" + target,
                                            "arbitrary-vendor/model-r7", "--json")
                self.assertEqual(code, 0, output)
                result = __import__("json").loads(output)
                values = model_config.parse_config(path, allow_symlink=False)
                tier_key = "BALANCED_DEEP" if adapter == "opencode" else "DEEP"
                suffix = "VARIANT" if adapter == "opencode" else "EFFORT"
                self.assertEqual(values[f"CFG_TIER_{tier_key}_MODEL"], "arbitrary-vendor/model-r7")
                self.assertEqual(values[f"CFG_TIER_{tier_key}_{suffix}"],
                                 model_config.parse_config(model_config.shipped_path(adapter))[f"CFG_TIER_{tier_key}_{suffix}"])
                self.assertEqual(Path(result["backup"]).read_bytes(), before)
                self.assertEqual(stat.S_IMODE(Path(result["backup"]).stat().st_mode),
                                 stat.S_IMODE(path.stat().st_mode))
                self.assertIn("#", path.read_text(encoding="utf-8"))
                resolved, receipt = model_config.resolve_config(adapter, runtime=home, source_root=ROOT)
                self.assertEqual(receipt.source, "user")
                self.assertEqual(resolved[f"CFG_TIER_{tier_key}_MODEL"], "arbitrary-vendor/model-r7")
                original = model_config.parse_config(model_config.shipped_path(adapter))
                for key, value in original.items():
                    if key != f"CFG_TIER_{tier_key}_MODEL":
                        self.assertEqual(values[key], value, key)
                consumer_env = dict(os.environ)
                for key in list(consumer_env):
                    if key.startswith(("AGENT_MODEL_", "AGENT_VARIANT_", "AGENT_REASONING_",
                                       "CLAUDE_MODEL_", "CLAUDE_EFFORT_",
                                       "CODEX_MODEL_", "CODEX_REASONING_")):
                        consumer_env.pop(key)
                script = "model-map.sh" if adapter == "claude" else "role-map.sh"
                mapped = subprocess.run([str(ROOT / "adapters" / adapter / "bin" / script),
                                         "deep maker"], env=consumer_env,
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(mapped.returncode, 0, mapped.stderr)
                consumed = dict(line.split("=", 1) for line in mapped.stdout.splitlines() if "=" in line)
                model_field = "exact_model_id" if adapter == "claude" else "model"
                budget_field = "variant" if adapter == "opencode" else "reasoning"
                self.assertEqual(consumed[model_field], "arbitrary-vendor/model-r7")
                self.assertEqual(consumed[budget_field], original[f"CFG_TIER_{tier_key}_{suffix}"])

    def test_declared_opencode_deep_tier_matches_roles_profiles_and_role_edits(self):
        import json
        path = self.user_path("opencode")
        path.parent.mkdir(parents=True)
        shipped = model_config.parse_config(model_config.shipped_path("opencode"))
        raw = settings._edit_bytes(model_config.shipped_path("opencode").read_bytes(), {
            "CFG_TIER_DEEP_MODEL": "arbitrary-provider/deep-r1",
            "CFG_TIER_DEEP_VARIANT": "xhigh",
            "CFG_MODEL_PROFILE_DEEP": "deep:xhigh",
            "CFG_MODEL_PROFILE_GRANULARITY_DEEP": "full",
        })
        path.write_bytes(raw)
        for role in ("deep maker", "deep reviewer", "deep orchestrator"):
            result = subprocess.run([str(ROOT / "adapters/opencode/bin/role-map.sh"), role],
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("model=arbitrary-provider/deep-r1", result.stdout)
            self.assertIn("variant=xhigh", result.stdout)
        code, out = self.run_cli("opencode", "role/deep maker", "arbitrary-provider/deep-r2", "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["target"]["tier"], "DEEP")
        values = model_config.parse_config(path)
        profile = model_profile.resolve_profile_values("opencode", values, "deep")
        self.assertEqual((profile["model"], profile["budget"], profile["granularity"]),
                         ("arbitrary-provider/deep-r2", "xhigh", "full"))
        self.assertEqual(values["CFG_TIER_BALANCED_DEEP_MODEL"], shipped["CFG_TIER_BALANCED_DEEP_MODEL"])
        self.assertEqual(path.with_name("models.conf.bak").read_bytes(), raw)

    def test_detached_profile_inherits_the_effective_tier_state(self):
        import model_follow_mark as mark

        date = "2026-12-14"
        for adapter in ("claude", "codex", "opencode"):
            path = self.user_path(adapter)
            path.parent.mkdir(parents=True, exist_ok=True)
            shipped = model_config.shipped_path(adapter).read_text()
            if adapter == "codex":
                shipped = re.sub(r"(?m)^CFG_MODEL_PROFILE_DEEP=.*$", "CFG_MODEL_PROFILE_DEEP=deep:xhigh", shipped)
            elif adapter == "opencode":
                shipped = shipped.replace("CFG_MODEL_PROFILE_DEEP=off", "CFG_MODEL_PROFILE_DEEP=balanced-deep:xhigh")
            values = settings.parse_text(shipped)
            profile = "CFG_MODEL_PROFILE_DEEP"
            tier, effort = values[profile].split(":")
            key = "CFG_TIER_" + tier.upper().replace("-", "_") + "_MODEL"
            old = values[key]
            for record, new, expected in (
                    (mark.keep_record(date), "other", mark.keep_record(date)),
                    (mark.follow_record(date, old, "newer"), "other", mark.keep_record(date)),
                    (mark.held_record(date, "rejected", old), "other", mark.held_record(date, "rejected", "other")),
                    (mark.follow_record(date, "earlier", old), "other", None),
                    (mark.follow_record(date, "earlier", old), old, mark.follow_record(date, "earlier", old))):
                with self.subTest(adapter=adapter, record=record, new=new):
                    text = settings.edit_text(shipped, {}, {key: record})
                    path.write_text(text)
                    same = settings.set_model(adapter, "profile/deep", old + "@" + effort)
                    self.assertEqual(same["status"], "unchanged")
                    self.assertEqual(path.read_text(), text)
                    settings.set_model(adapter, "profile/deep", new + ("@low" if effort != "low" else "@high"))
                    marks = mark.read_marks(path.read_text())
                    self.assertEqual(marks[key], record)
                    self.assertEqual(marks.get(profile), expected)

    def test_profile_edit_is_independent_and_omitted_budget_is_preserved(self):
        adapter, home = "codex", self.root / "codex"
        path = self.user_path(adapter, home)
        path.parent.mkdir(parents=True)
        path.write_bytes(model_config.shipped_path(adapter).read_bytes().replace(b"\n", b"\r\n"))
        original_bytes = path.read_bytes()
        original = model_config.parse_config(path)
        settings.set_model(adapter, "profile/light", "vendor-custom-light", runtime=home,
                           environ=self.env, source_root=ROOT)
        after = model_config.parse_config(path)
        updated_bytes = path.read_bytes()
        self.assertNotIn(b"\n", updated_bytes.replace(b"\r\n", b""))
        self.assertEqual(updated_bytes.count(b"\r\n"), original_bytes.count(b"\r\n"))
        self.assertEqual(updated_bytes.count(b"#"), original_bytes.count(b"#"))
        self.assertEqual(after["CFG_MODEL_PROFILE_LIGHT"],
                         f"model/vendor-custom-light:{original['CFG_MODEL_PROFILE_LIGHT'].split(':', 1)[1]}")
        for key, value in original.items():
            if key != "CFG_MODEL_PROFILE_LIGHT":
                self.assertEqual(after[key], value, key)
        selected, receipt = model_profile.resolve_runtime_profile(
            adapter, "light", runtime=home, source_root=ROOT)
        self.assertEqual(receipt.source, "user")
        self.assertEqual(selected["model"], "vendor-custom-light")

    def test_role_alias_updates_shared_tier_only_and_cli_json(self):
        adapter, home = "claude", self.home / ".claude"
        before = model_config.parse_config(model_config.shipped_path(adapter))
        code, output = self.run_cli(adapter, "role/fast reviewer", "vendor-reviewer@high", "--json")
        self.assertEqual(code, 0, output)
        result = __import__("json").loads(output)
        self.assertEqual(result["target"]["kind"], "role")
        self.assertEqual(result["target"]["tier"], "LIGHT")
        self.assertTrue(result["target"]["shared"])
        after = model_config.parse_config(self.user_path(adapter, home))
        self.assertEqual(after["CFG_TIER_LIGHT_MODEL"], "vendor-reviewer")
        self.assertEqual(after["CFG_TIER_LIGHT_EFFORT"], "high")
        self.assertEqual(after["CFG_TIER_DEEP_EFFORT"], before["CFG_TIER_DEEP_EFFORT"])
        self.assertEqual(after["CFG_ROLES_LIGHT"], before["CFG_ROLES_LIGHT"])
        balanced, _ = model_profile.resolve_runtime_profile(adapter, "balanced", runtime=home, source_root=ROOT)
        light, _ = model_profile.resolve_runtime_profile(adapter, "light", runtime=home, source_root=ROOT)
        self.assertEqual((balanced["model"], balanced["budget"]), ("vendor-reviewer", "high"))
        self.assertEqual((light["model"], light["budget"]), ("claude-haiku-5-5", "xhigh"))

    def test_explicit_top_opt_in_from_old_user_copies(self):
        import json
        for adapter in model_config.ADAPTERS:
            with self.subTest(adapter=adapter):
                path = self.user_path(adapter)
                path.parent.mkdir(parents=True, exist_ok=True)
                original = b"".join(line for line in model_config.shipped_path(adapter).read_bytes().splitlines(keepends=True)
                                    if not line.startswith(b"CFG_MODEL_PROFILE_TOP="))
                if adapter == "opencode":
                    import re
                    original = re.sub(rb"(?m)^CFG_MODEL_PROFILE_DEEP=.*$",
                                      b"CFG_MODEL_PROFILE_DEEP=model/private-provider/previous:max", original)
                path.write_bytes(original)
                fallback = model_profile.resolve_profile_values(
                    adapter, model_config.parse_config(path), "top" if adapter == "opencode" else "deep")
                code, output = self.run_cli_v1(adapter, "profile/top", "vendor-top", "--dry-run", "--json")
                self.assertEqual(code, 0, output)
                self.assertEqual(json.loads(output)["status"], "planned")
                self.assertEqual(path.read_bytes(), original)
                code, output = self.run_cli_v1(adapter, "profile/top", "vendor-top", "--json")
                self.assertEqual(code, 0, output)
                result = json.loads(output)
                self.assertEqual(result["old_model"], None)
                self.assertEqual(Path(result["backup"]).read_bytes(), original)
                top = model_profile.resolve_profile_values(adapter, model_config.parse_config(path), "top")
                self.assertEqual((top["model"], top["budget"]), ("vendor-top", fallback["budget"]))
                code, output = self.run_cli_v1(adapter, "profile/top", "vendor-top", "--json")
                self.assertEqual(code, 0, output)
                self.assertEqual(json.loads(output)["status"], "unchanged")
                code, output = self.run_cli_v1(adapter, "profile/top", "vendor-next@high", "--json")
                self.assertEqual(code, 0, output)
                self.assertEqual(model_profile.resolve_profile_values(adapter, model_config.parse_config(path), "top")["budget"], "high")
                code, output = self.run_cli_v1(adapter, "profile/top", "bad model", "--json")
                self.assertEqual(code, 64, output)

    def test_opencode_role_families_use_installed_cli_and_real_shell_consumer(self):
        import json
        path = self.user_path("opencode")
        code, output = self.run_cli_v1("opencode", "role/fast reviewer",
                                    "arbitrary-role-model@high", "--dry-run", "--json")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["target"]["tier"], "MINI")
        self.assertFalse(path.parent.exists())
        consumer_env = dict(os.environ)
        for key in list(consumer_env):
            if key.startswith(("AGENT_MODEL_", "AGENT_VARIANT_", "AGENT_EXTERNAL_")):
                consumer_env.pop(key)
        for role, family, tier in [("fast reviewer", "fast", "MINI"),
                                   ("fast implementer", "balanced", "LIGHT"),
                                   ("deep maker", "deep", "BALANCED_DEEP"),
                                   ("fast_fact-checker", "fast", "MINI"),
                                   ("deep-editor", "deep", "BALANCED_DEEP")]:
            with self.subTest(role=role):
                before = model_config.parse_config(path if path.exists() else
                                                  model_config.shipped_path("opencode"))
                model = "arbitrary-role-model-" + tier.lower()
                code, output = self.run_cli_v1("opencode", "role/" + role, model + "@high", "--json")
                self.assertEqual(code, 0, output)
                result = json.loads(output)
                self.assertEqual(result["target"]["tier"], tier)
                after = model_config.parse_config(path)
                for key, value in before.items():
                    if key not in {f"CFG_TIER_{tier}_MODEL", f"CFG_TIER_{tier}_VARIANT"}:
                        self.assertEqual(after[key], value, key)
                mapped = subprocess.run([str(ROOT / "adapters/opencode/bin/role-map.sh"), role],
                                        env=consumer_env, text=True, capture_output=True, timeout=10)
                self.assertEqual(mapped.returncode, 0, mapped.stderr)
                values = dict(line.split("=", 1) for line in mapped.stdout.splitlines() if "=" in line)
                self.assertEqual(values["family"], family)
                self.assertEqual(values["model"], model)
                self.assertEqual(values["variant"], "high")
        before = path.read_bytes()
        backups = sorted(path.parent.glob("models.conf.bak*"))
        code, output = self.run_cli_v1("opencode", "role/fast reviewer", "omitted-budget-model", "--json")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["new_budget"], "high")
        before = path.read_bytes()
        backups = sorted(path.parent.glob("models.conf.bak*"))
        code, output = self.run_cli_v1("opencode", "role/external adversary", "external-model", "--json")
        self.assertEqual(code, 64, output)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sorted(path.parent.glob("models.conf.bak*")), backups)

    def test_dry_run_noop_invalid_and_malformed_do_not_mutate_or_create_state(self):
        missing_home = self.root / "dry"
        path = model_config.user_path("codex", runtime=missing_home)
        result = settings.set_model("codex", "deep", "new-model", runtime=missing_home,
                                    environ=self.env, source_root=ROOT, dry_run=True)
        self.assertEqual(result["status"], "planned")
        self.assertFalse(path.parent.exists())
        with self.assertRaises(settings.ModelSettingsError):
            settings.set_model("codex", "unknown-target", "new-model", runtime=missing_home,
                               environ=self.env, source_root=ROOT)
        self.assertFalse(path.parent.exists())

        malformed_home = self.root / "bad"
        malformed = model_config.user_path("claude", runtime=malformed_home)
        malformed.parent.mkdir(parents=True)
        raw = b"CFG_TIER_DEEP_MODEL=only-one-key\n# keep\n"
        malformed.write_bytes(raw)
        with self.assertRaisesRegex(settings.ModelSettingsError, "user config preserved"):
            settings.set_model("claude", "deep", "another-model", runtime=malformed_home,
                               environ=self.env, source_root=ROOT)
        self.assertEqual(malformed.read_bytes(), raw)

        code, output = self.run_cli("codex", "unknown-target", "model-x", "--json")
        self.assertEqual(code, 64)
        self.assertEqual(__import__("json").loads(output)["status"], "invalid-arguments")
        self.assertFalse(self.user_path("codex", self.home / ".codex").exists())

    def test_requested_missing_balanced_materializes_only_that_profile(self):
        adapter, home = "codex", self.root / "derived-balanced"
        shipped = model_config.parse_config(model_config.shipped_path(adapter))
        original = model_config.shipped_path(adapter).read_text(encoding="utf-8")
        raw = "".join(line for line in original.splitlines(keepends=True)
                      if not line.startswith(("CFG_MODEL_PROFILE_BALANCED=",
                                              "CFG_MODEL_PROFILE_GRANULARITY_BALANCED=")))
        path = self.user_path(adapter, home)
        path.parent.mkdir(parents=True)
        path.write_text(raw, encoding="utf-8")
        before_values, receipt = model_config.resolve_config(adapter, runtime=home, source_root=ROOT)
        self.assertEqual(receipt.source, "user")
        self.assertEqual(model_profile.resolve_profile_values(adapter, before_values, "balanced")["budget"], "high")
        settings.set_model(adapter, "profile/balanced", "custom-balanced", runtime=home,
                           environ=self.env, source_root=ROOT)
        after = model_config.parse_config(path)
        self.assertEqual(after["CFG_MODEL_PROFILE_BALANCED"], "model/custom-balanced:high")
        for key, value in shipped.items():
            if key not in {"CFG_MODEL_PROFILE_BALANCED", "CFG_MODEL_PROFILE_GRANULARITY_BALANCED"}:
                self.assertEqual(after[key], value, key)

    def test_noop_does_not_create_lock_backup_or_rewrite(self):
        adapter, home = "opencode", self.root / "opencode"
        path = self.user_path(adapter, home)
        path.parent.mkdir(parents=True)
        raw = model_config.shipped_path(adapter).read_bytes()
        path.write_bytes(raw)
        state_before = self.state.exists()
        current_model = model_config.parse_config(path)["CFG_TIER_LIGHT_MODEL"]
        result = settings.set_model(adapter, "tier/light", current_model,
                                    runtime=home, environ=self.env, source_root=ROOT)
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(list(path.parent.glob("models.conf.bak*")), [])
        self.assertEqual(self.state.exists(), state_before)

    def test_native_runtime_and_dispatch_policy_sentinels_are_untouched(self):
        for adapter in model_config.ADAPTERS:
            with self.subTest(adapter=adapter):
                runtime = {"claude": self.home / ".claude",
                           "codex": self.home / ".codex",
                           "opencode": self.home / ".config" / "opencode"}[adapter]
                native = runtime / ("settings.json" if adapter == "claude" else
                                    "config.toml" if adapter == "codex" else "opencode.json")
                native.parent.mkdir(parents=True, exist_ok=True)
                native.write_bytes(b"native sentinel\x00\n")
                policy = self.home / ".config/hearting/dispatch-defaults.yaml"
                policy.parent.mkdir(parents=True, exist_ok=True)
                policy.write_bytes(b"policy sentinel\n")
                native_before, policy_before = native.read_bytes(), policy.read_bytes()
                target = "deep" if adapter != "opencode" else "balanced-deep"
                settings.set_model(adapter, target, "independent-model", runtime=runtime,
                                   environ=self.env, source_root=ROOT)
                self.assertEqual(native.read_bytes(), native_before)
                self.assertEqual(policy.read_bytes(), policy_before)

    def test_cooperating_concurrent_profile_edits_compose(self):
        adapter, home = "codex", self.root / "codex-concurrent"
        outcomes, errors = [], []

        def edit(target, model):
            try:
                outcomes.append(settings.set_model(adapter, target, model, runtime=home,
                                                   environ=self.env, source_root=ROOT))
            except Exception as exc:  # retained for an assertion in the parent thread
                errors.append(exc)

        threads = [threading.Thread(target=edit, args=("profile/light", "vendor-light")),
                   threading.Thread(target=edit, args=("profile/mini", "vendor-mini"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(any(thread.is_alive() for thread in threads), "cooperating edit hung")
        self.assertEqual(errors, [])
        values = model_config.parse_config(self.user_path(adapter, home))
        self.assertEqual(values["CFG_MODEL_PROFILE_LIGHT"], "model/vendor-light:high")
        self.assertEqual(values["CFG_MODEL_PROFILE_MINI"], "model/vendor-mini:high")

    def test_opencode_variant_observation_gates_saves(self):
        import json
        observation = {
            "state": "available",
            "models": ("opencode-go/gemini-4-argon", "opencode-go/glm-5.3-flash"),
            "variants": {
                "opencode-go/gemini-4-argon": ("low", "medium", "high"),
                "opencode-go/glm-5.3-flash": ("low", "high", "max"),
            },
            "observed_at": 1.0,
        }
        unknown = {"state": "unknown", "models": (), "variants": {}, "observed_at": None}

        # (a) A confirmed-unsupported top edit leaves an existing user file byte-identical.
        home = self.root / "variant-existing"
        path = self.user_path("opencode", home)
        path.parent.mkdir(parents=True)
        raw = model_config.shipped_path("opencode").read_bytes()
        path.write_bytes(raw)
        with self.assertRaisesRegex(
                settings.ModelSettingsUsageError,
                r"Variant unavailable for opencode-go/gemini-4-argon: xhigh "
                r"\(지원: low, medium, high\)"):
            settings.set_model("opencode", "profile/top",
                               "opencode-go/gemini-4-argon@xhigh", runtime=home,
                               environ=self.env, source_root=ROOT,
                               variant_observation=observation)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(list(path.parent.glob("models.conf.bak*")), [])

        # The same rejection creates no user config directory when none exists.
        missing_home = self.root / "variant-missing"
        missing_path = self.user_path("opencode", missing_home)
        with self.assertRaises(settings.ModelSettingsUsageError):
            settings.set_model("opencode", "profile/top",
                               "opencode-go/gemini-4-argon@xhigh", runtime=missing_home,
                               environ=self.env, source_root=ROOT,
                               variant_observation=observation)
        self.assertFalse(missing_path.parent.exists())

        # A byte-identical no-op re-save of an unsupported legacy value is refused too.
        legacy_home = self.root / "variant-legacy"
        legacy_path = self.user_path("opencode", legacy_home)
        legacy_path.parent.mkdir(parents=True)
        legacy = settings._edit_bytes(
            model_config.shipped_path("opencode").read_bytes(),
            {"CFG_MODEL_PROFILE_TOP": "model/opencode-go/gemini-4-argon:xhigh"})
        legacy_path.write_bytes(legacy)
        with self.assertRaisesRegex(settings.ModelSettingsUsageError, "Variant unavailable"):
            settings.set_model("opencode", "profile/top",
                               "opencode-go/gemini-4-argon@xhigh", runtime=legacy_home,
                               environ=self.env, source_root=ROOT,
                               variant_observation=observation)
        self.assertEqual(legacy_path.read_bytes(), legacy)
        self.assertEqual(list(legacy_path.parent.glob("models.conf.bak*")), [])

        # (b) and (c) observed supported variants save.
        accepted_home = self.root / "variant-accepted"
        accepted = self.user_path("opencode", accepted_home)
        result = settings.set_model("opencode", "profile/top",
                                    "opencode-go/gemini-4-argon@high", runtime=accepted_home,
                                    environ=self.env, source_root=ROOT,
                                    variant_observation=observation)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["new_budget"], "high")
        self.assertIn("model/opencode-go/gemini-4-argon:high", accepted.read_text())
        result = settings.set_model("opencode", "profile/top",
                                    "opencode-go/glm-5.3-flash@max", runtime=accepted_home,
                                    environ=self.env, source_root=ROOT,
                                    variant_observation=observation)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["new_budget"], "max")
        self.assertIn("model/opencode-go/glm-5.3-flash:max", accepted.read_text())

        # (d) An unknown catalog state or an unobserved model keeps the person's
        # explicit variant: only an observed unsupported pair is refused.
        for label, observed in (
                ("state", unknown),
                ("model", {"state": "available", "models": ("opencode-go/glm-5.3-flash",),
                           "variants": {"opencode-go/glm-5.3-flash": ("low", "high", "max")},
                           "observed_at": 1.0})):
            with self.subTest(unknown=label):
                result = settings.set_model("opencode", "profile/top",
                                            "opencode-go/gemini-4-argon@xhigh",
                                            runtime=self.root / ("variant-unknown-" + label),
                                            environ=self.env, source_root=ROOT,
                                            variant_observation=observed)
                self.assertEqual(result["new_budget"], "xhigh")

        # (e) A suffix omission keeps the preserved budget even when unobserved.
        omitted_home = self.root / "variant-omitted"
        result = settings.set_model("opencode", "profile/light",
                                    "opencode-go/gemini-4-argon", runtime=omitted_home,
                                    environ=self.env, source_root=ROOT,
                                    variant_observation=unknown)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["new_budget"], "max")

        # (f) runtime-default is always allowed, observed or not.
        result = settings.set_model("opencode", "profile/light",
                                    "opencode-go/gemini-4-argon@runtime-default",
                                    runtime=omitted_home, environ=self.env,
                                    source_root=ROOT, variant_observation=unknown)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["new_budget"], "runtime-default")

        # The adapter guard leaves Claude/Codex and no-observation callers unchanged.
        for adapter in ("claude", "codex"):
            settings.set_model(adapter, "profile/deep", "arbitrary-vendor/model@xhigh",
                               runtime=self.root / adapter, environ=self.env,
                               source_root=ROOT, variant_observation=observation)
        settings.set_model("opencode", "profile/top", "opencode-go/gemini-4-argon@xhigh",
                           runtime=self.root / "variant-none", environ=self.env,
                           source_root=ROOT, variant_observation=None)

    def _catalog_service(self, rows):
        import json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        payload = {"location": {"directory": os.getcwd()}, "data": rows}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        path = self.state / "opencode" / "service.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "version": "2.0.32", "url": f"http://127.0.0.1:{server.server_port}",
            "pid": os.getpid(), "password": "fixture-private-password",
        }))
        path.chmod(0o600)
        return path

    def test_opencode_cli_uses_catalog_observation_for_explicit_variants(self):
        import json
        rows = [
            {"providerID": "opencode-go", "id": "gemini-4-argon", "modelID": "argon",
             "enabled": True, "status": "active",
             "variants": [{"id": "low", "settings": {}}, {"id": "medium"}, {"id": "high"}]},
            {"providerID": "opencode-go", "id": "glm-5.3-flash", "modelID": "glm",
             "enabled": True, "status": "active",
             "variants": [{"id": "low"}, {"id": "high"}, {"id": "max"}]},
        ]
        self._catalog_service(rows)
        path = self.user_path("opencode")

        code, output = self.run_cli("opencode", "profile/top",
                                    "opencode-go/gemini-4-argon@xhigh", "--json")
        self.assertEqual(code, 64, output)
        rejected = json.loads(output)
        self.assertEqual(rejected["status"], "invalid-arguments")
        self.assertIn("Variant unavailable for opencode-go/gemini-4-argon: xhigh "
                      "(지원: low, medium, high)", rejected["error"])
        self.assertFalse(path.parent.exists())

        code, output = self.run_cli("opencode", "profile/top",
                                    "opencode-go/gemini-4-argon@high", "--json")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["new_budget"], "high")
        code, output = self.run_cli("opencode", "profile/top",
                                    "opencode-go/glm-5.3-flash@max", "--json")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["new_budget"], "max")

    def test_opencode_cli_keeps_an_explicit_variant_when_the_catalog_is_unknown(self):
        import json
        path = self.user_path("opencode")
        with mock.patch.dict(os.environ, {"OPENCODE_RUNTIME_VERSION": "2.0.32"}):
            code, output = self.run_cli("opencode", "profile/top",
                                        "opencode-go/gemini-4-argon@xhigh", "--json")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["new_budget"], "xhigh")
        self.assertIn("model/opencode-go/gemini-4-argon:xhigh", path.read_text())
        # The context-window scalar never needs the variant catalog.
        with mock.patch.dict(os.environ, {"OPENCODE_RUNTIME_VERSION": "2.0.32"}):
            code, output = self.run_cli("opencode", "context-window", "800000", "--json")
        self.assertEqual(code, 0, output)

    def test_noncooperating_successor_is_not_overwritten_after_preimage_check(self):
        adapter, home = "claude", self.root / "successor"
        path = self.user_path(adapter, home)
        path.parent.mkdir(parents=True)
        path.write_bytes(model_config.shipped_path(adapter).read_bytes())
        successor = path.read_bytes().replace(b"CFG_TIER_DEEP_MODEL=opus", b"CFG_TIER_DEEP_MODEL=successor")
        original_atomic = safe_fs.atomic_write_bytes

        def race(auth, payload, mode, **kwargs):
            temporary = path.with_name("successor.tmp")
            temporary.write_bytes(successor)
            # destructive-ok: reason=simulate a noncooperating successor before the CAS check; boundary=two exact config leaves inside this test's temporary runtime home
            os.replace(temporary, path)
            return original_atomic(auth, payload, mode, **kwargs)

        with mock.patch.object(settings.safe_fs, "atomic_write_bytes", side_effect=race):
            with self.assertRaises(safe_fs.SafetyError):
                settings.set_model(adapter, "deep", "our-model", runtime=home,
                                   environ=self.env, source_root=ROOT)
        self.assertEqual(path.read_bytes(), successor)

    # -- `keep` and `follow`: the value stays, the cell's end-of-line record changes ---------------

    TIER = {"claude": "deep", "codex": "deep", "opencode": "balanced-deep"}

    def seeded(self, adapter, name="mark"):
        home = self.root / name / adapter
        path = self.user_path(adapter, home)
        path.parent.mkdir(parents=True)
        path.write_bytes(model_config.shipped_path(adapter).read_bytes())
        return home, path

    def line(self, path, key):
        return next(l for l in path.read_text().splitlines() if l.startswith(key + "="))

    def test_keep_and_follow_mark_the_cell_and_leave_the_value_alone(self):
        import model_follow_mark
        for adapter in model_config.ADAPTERS:
            with self.subTest(adapter=adapter):
                home, path = self.seeded(adapter)
                original = path.read_bytes()
                tier = self.TIER[adapter]
                key = f"CFG_TIER_{tier.upper().replace('-', '_')}_MODEL"
                value = model_config.parse_config(path)[key]
                kept = settings.set_model(adapter, f"tier/{tier}", "keep", runtime=home, environ=self.env, source_root=ROOT)
                self.assertEqual((kept["status"], kept["changed_keys"], kept["mark"]), ("changed", [key], "keep"))
                self.assertEqual(Path(kept["backup"]).read_bytes(), original)
                self.assertEqual(model_config.parse_config(path), model_config.parse_config(Path(kept["backup"])))
                self.assertEqual(model_follow_mark.read_marks(path.read_text())[key]["kind"], "keep")
                self.assertEqual(model_config.parse_config(path)[key], value)
                changed_lines = [(a, b) for a, b in zip(original.decode().splitlines(), path.read_text().splitlines()) if a != b]
                self.assertEqual(len(changed_lines), 1)
                again = settings.set_model(adapter, f"tier/{tier}", "keep", runtime=home, environ=self.env, source_root=ROOT)
                self.assertEqual((again["status"], again["backup"]), ("unchanged", None))
                freed = settings.set_model(adapter, f"tier/{tier}", "follow", runtime=home, environ=self.env, source_root=ROOT)
                self.assertEqual(freed["status"], "changed")
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(settings.set_model(adapter, f"tier/{tier}", "follow", runtime=home, environ=self.env,
                                                    source_root=ROOT)["status"], "unchanged")

    def test_a_record_that_differs_is_a_change_even_when_the_value_is_the_same(self):
        import model_follow_mark
        home, path = self.seeded("codex")
        value = model_config.parse_config(path)["CFG_TIER_DEEP_MODEL"]
        text = path.read_text().replace("CFG_TIER_DEEP_MODEL=" + value,
                                        "CFG_TIER_DEEP_MODEL=" + value + " # auto-follow 2026-11-01: other-1 -> " + value)
        path.write_text(text)  # a person went back to the earlier value: held by the record
        result = settings.set_model("codex", "tier/deep", "keep", runtime=home, environ=self.env, source_root=ROOT)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(model_follow_mark.read_marks(path.read_text())["CFG_TIER_DEEP_MODEL"]["kind"], "keep")

    def test_the_users_own_comment_on_the_line_stays_through_keep_and_follow(self):
        home, path = self.seeded("claude")
        value = model_config.parse_config(path)["CFG_TIER_DEEP_MODEL"]
        path.write_text(path.read_text().replace("CFG_TIER_DEEP_MODEL=" + value,
                                                 "CFG_TIER_DEEP_MODEL=" + value + "   # my deep model, do not touch"))
        settings.set_model("claude", "tier/deep", "keep", runtime=home, environ=self.env, source_root=ROOT)
        line = self.line(path, "CFG_TIER_DEEP_MODEL")
        self.assertIn("# my deep model, do not touch", line)
        self.assertEqual(line.count("auto-follow"), 1)
        settings.set_model("claude", "tier/deep", "follow", runtime=home, environ=self.env, source_root=ROOT)
        self.assertEqual(self.line(path, "CFG_TIER_DEEP_MODEL"), "CFG_TIER_DEEP_MODEL=" + value + " # my deep model, do not touch")

    def test_keep_and_follow_have_a_dry_run_that_writes_nothing(self):
        for adapter in model_config.ADAPTERS:
            with self.subTest(adapter=adapter):
                home, path = self.seeded(adapter, "dry-mark")
                original = path.read_bytes()
                tier = f"tier/{self.TIER[adapter]}"
                for action in ("keep", "follow"):
                    result = settings.set_model(adapter, tier, action, runtime=home, environ=self.env,
                                                source_root=ROOT, dry_run=True)
                    self.assertEqual(result["status"], "planned" if action == "keep" else "unchanged")
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["models.conf"])
                settings.set_model(adapter, tier, "keep", runtime=home, environ=self.env, source_root=ROOT)
                held = path.read_bytes()
                planned = settings.set_model(adapter, tier, "follow", runtime=home, environ=self.env,
                                             source_root=ROOT, dry_run=True)
                self.assertEqual((planned["status"], path.read_bytes()), ("planned", held))
                self.assertIn("would follow", planned["lines"][0])

    def test_keep_needs_a_line_that_names_a_model_and_takes_no_budget(self):
        home, path = self.seeded("codex")
        text = re.sub(r"(?m)^CFG_MODEL_PROFILE_DEEP=.*$", "CFG_MODEL_PROFILE_DEEP=deep:xhigh", path.read_text())
        path.write_text(text)
        original = path.read_bytes()
        with self.assertRaisesRegex(settings.ModelSettingsUsageError, "does not name a model"):
            settings.set_model("codex", "profile/deep", "keep", runtime=home, environ=self.env, source_root=ROOT)
        with self.assertRaisesRegex(settings.ModelSettingsUsageError, "takes no @budget"):
            settings.set_model("codex", "tier/deep", "keep@high", runtime=home, environ=self.env, source_root=ROOT)
        with self.assertRaises(settings.ModelSettingsUsageError):
            settings.set_model("codex", "tier/nope", "keep", runtime=home, environ=self.env, source_root=ROOT)
        self.assertEqual(path.read_bytes(), original)
        settings.set_model("codex", "profile/deep", "some-model@high", runtime=home, environ=self.env, source_root=ROOT)
        self.assertEqual(settings.set_model("codex", "profile/deep", "keep", runtime=home, environ=self.env,
                                            source_root=ROOT)["status"], "changed")
        missing = self.root / "none"
        with self.assertRaises(settings.ModelSettingsError):
            settings.set_model("codex", "tier/deep", "keep", runtime=missing, environ=self.env, source_root=ROOT)
        self.assertFalse(missing.exists())

    def test_the_command_line_takes_keep_and_follow_and_help_says_so(self):
        import json
        home = self.home / ".codex"
        path = self.user_path("codex", home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(model_config.shipped_path("codex").read_bytes())
        code, output = self.run_cli("codex", "tier/deep", "keep", "--dry-run", "--json")
        self.assertEqual((code, json.loads(output)["status"]), (0, "planned"), output)
        code, output = self.run_cli("codex", "tier/deep", "keep", "--json")
        self.assertEqual((code, json.loads(output)["status"]), (0, "changed"), output)
        code, output = self.run_cli("codex", "tier/deep", "follow", "--json")
        self.assertEqual((code, json.loads(output)["status"]), (0, "changed"), output)
        code, output = self.run_cli("codex", "tier/deep", "keep@high", "--json")
        self.assertEqual((code, json.loads(output)["status"]), (64, "invalid-arguments"), output)
        launcher = self.root / "bin" / "hearting"
        helped = subprocess.run([str(launcher), "model", "set", "--help"], env=dict(os.environ), text=True,
                                capture_output=True, timeout=10)
        self.assertIn("keep or follow", " ".join(helped.stdout.split()))

    def test_edit_file_rewrites_given_lines_through_the_same_steps_and_bounds_the_lock_wait(self):
        import model_follow_mark
        home, path = self.seeded("codex")
        original = path.read_bytes()
        key = "CFG_TIER_LIGHT_MODEL"
        build = lambda text: {"changed": {key: "new-light"}, "marks": {key: model_follow_mark.keep_record("2026-11-21")}}  # noqa: E731
        with safe_fs.TargetLock(path):
            with self.assertRaises(safe_fs.SafetyError) as raised:
                settings.edit_file("codex", build, runtime=home, environ=self.env, source_root=ROOT, lock_wait=0.1)
        self.assertEqual(raised.exception.code, "lock-timeout")
        self.assertEqual((path.read_bytes(), sorted(p.name for p in path.parent.iterdir() if "bak" in p.name)), (original, []))
        planned = settings.edit_file("codex", build, runtime=home, environ=self.env, source_root=ROOT, dry_run=True)
        self.assertEqual((planned["status"], path.read_bytes()), ("planned", original))
        done = settings.edit_file("codex", build, runtime=home, environ=self.env, source_root=ROOT, lock_wait=2)
        self.assertEqual(done["status"], "changed")
        self.assertEqual(Path(done["backup"]).read_bytes(), original)
        self.assertEqual(model_config.parse_config(path)[key], "new-light")
        invalid = lambda text: {"changed": {"CFG_MODEL_PROFILE_LIGHT": "model/no-effort"}, "marks": {}}  # noqa: E731
        before = path.read_bytes()
        with self.assertRaises(Exception):
            settings.edit_file("codex", invalid, runtime=home, environ=self.env, source_root=ROOT)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
