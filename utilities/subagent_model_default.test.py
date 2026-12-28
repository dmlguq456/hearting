"""The native sub-agent role default each runtime realizes (PG-13)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import model_profile  # noqa: E402
import native_agents  # noqa: E402


def shipped(adapter):
    return model_profile.load_config(ROOT / "adapters" / adapter / "config" / "models.conf")


class NativeDefaultTests(unittest.TestCase):
    def test_light_profile_per_adapter(self):
        self.assertEqual(native_agents.native_subagent_default("codex", shipped("codex"))["model"], "gpt-6.1-terra")
        self.assertEqual(native_agents.native_subagent_default("claude", shipped("claude"))["model"], "claude-haiku-5-5")
        self.assertTrue(native_agents.native_subagent_default("opencode", shipped("opencode"))["model"]
                        .startswith("opencode-go/"))

    def test_main_session_only_model_is_never_the_default(self):
        cfg = dict(shipped("codex"))
        cfg["CFG_MAIN_SESSION_ONLY_MODELS"] = "gpt-6.1-terra"
        self.assertIsNone(native_agents.native_subagent_default("codex", cfg))

    def test_codex_plan_carries_the_default_only_where_the_home_lists_it(self):
        renderer = ROOT / "adapters/codex/bin/sync-native-agents.py"
        cache = json.dumps({"models": [{"slug": "gpt-6.1-terra", "supported_in_api": True,
                                        "supported_reasoning_levels": [{"effort": "high"}]}]})
        with tempfile.TemporaryDirectory(prefix="subagent-default-") as raw:
            home = Path(raw)
            catalog = 'model_catalog_json = "catalog.json"\n'
            for text, listed, expected in ((catalog, cache, "gpt-6.1-terra"),
                                           (catalog, None, None),
                                           ('model = "gpt-6.1"\n', cache, None),
                                           ('model_provider = "ollama"\n' + catalog, cache, None)):
                (home / "config.toml").write_text(text, encoding="utf-8")
                (home / "models_cache.json").write_text(cache, encoding="utf-8")
                cache_path = home / "catalog.json"
                cache_path.unlink(missing_ok=True)
                if listed:
                    cache_path.write_text(listed, encoding="utf-8")
                plan = json.loads(subprocess.run([sys.executable, "-B", str(renderer), "--runtime-home", str(home),
                                                  "--json"], text=True, capture_output=True, check=True).stdout)
                value = plan["default_subagent"]
                self.assertEqual(value and value["default_subagent_model"], expected)


class OpenCodeDefaultTests(unittest.TestCase):
    """PG-13 limit: OpenCode built-ins keep the parent session's model (F3).

    The plugin's only places to set a built-in's model are process-wide and do not
    see the parent's actual model, so the `config` hook helper returns the user's
    built-in entries as they are, whatever provider the file's `model` names.
    """

    def test_config_hook_leaves_builtin_subagents_inheriting(self):
        with tempfile.TemporaryDirectory(prefix="subagent-oc-") as raw:
            home = Path(raw)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
                   "XDG_CONFIG_HOME": str(home / ".config")}
            values = dict(shipped("opencode"))
            provider = native_agents.native_subagent_default("opencode", values)["model"].split("/", 1)[0]
            for config in ({"model": f"{provider}/main"},
                           {"model": f"{provider}/main", "agent": {"general": {"prompt": "x"}}}):
                done = subprocess.run([sys.executable, "-B", str(ROOT / "utilities/opencode_context_window.py")],
                                      input=json.dumps({"config": config}) + "\n", text=True,
                                      capture_output=True, env=env, timeout=60)
                out = json.loads(done.stdout)
                self.assertNotIn("subagent_default", out)
                for key in ("agent", "agents"):
                    for agent in ("general", "explore"):
                        self.assertNotIn("model", (out["config"].get(key) or {}).get(agent) or {})

    def test_plugin_sets_no_builtin_model(self):
        plugin = (ROOT / "adapters/opencode/plugins/hearting-guards.js").read_text(encoding="utf-8")
        self.assertNotIn("agent.transform", plugin)
        self.assertNotIn("subagent_default", plugin)


class WindowScenarioTable(unittest.TestCase):
    def test_the_opencode_window_scenario_aims_every_profile_that_is_on_at_its_loopback_models(self):
        """12-27: the shipped profiles name their models, so a copy that changed the tier rows alone kept the account's own
        models: every named sub-agent then started nothing, and the scenario read that as a missing definition."""
        import harness_behavior_cases_subagent_model as scenario
        import model_config
        import model_profile
        shipped = model_config.shipped_path("opencode", source_root=ROOT).read_text(encoding="utf-8")
        by_tier = re.sub(r"(?m)^(CFG_MODEL_PROFILE_(?:LIGHT|BALANCED))=.*$", r"\1=light:max", shipped)
        with tempfile.TemporaryDirectory() as tmp:
            for table in (shipped, by_tier):
                path = Path(tmp) / "models.conf"
                path.write_text(scenario.opencode_fixture_conf(table), encoding="utf-8")
                config = model_profile.load_config(path)
                for profile, model in (("light", scenario.OPENCODE_LIGHT), ("balanced", scenario.OPENCODE_BALANCED),
                                       ("balanced-deep", scenario.OPENCODE_DEEP)):
                    self.assertEqual(model_profile.resolve_profile_values("opencode", config, profile)["model"], "fixture/" + model)
                with self.assertRaises(model_profile.ProfileNotSet):     # what the shipped table has off stays off
                    model_profile.resolve_profile_values("opencode", config, "deep")
        with self.assertRaises(ValueError):
            scenario.opencode_fixture_conf("CFG_MODEL_PROFILE_DEEP=off\n")


if __name__ == "__main__":
    unittest.main()
