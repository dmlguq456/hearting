#!/usr/bin/env python3

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


PROFILE = load("portable_model_profile", ROOT / "utilities" / "model_profile.py")
import model_config  # noqa: E402
WRAPPERS = {
    adapter: load(
        f"{adapter}_profile_wrapper",
        ROOT / "adapters" / adapter / "bin" / "dispatch-headless.py",
    )
    for adapter in ("claude", "codex", "opencode")
}


def declared_point(config, profile):
    tier, budget = config[f"CFG_MODEL_PROFILE_{profile.upper().replace('-', '_')}"].split(":", 1)
    if tier.startswith("model/"):
        return tier[len("model/"):], budget
    key = tier.upper().replace("-", "_")
    return config[f"CFG_TIER_{key}_MODEL"], budget


def args(adapter: str, profile: str, **overrides):
    budget_key = {"claude": "effort", "codex": "reasoning", "opencode": "variant"}[adapter]
    values = {
        "model_profile": profile,
        "registered_worker": 1,
        "dispatch_depth": 2,
        "worker_type": "stage",
        "inherit_model_settings": False,
        "model_role": "fast implementer",
        "model": None,
        budget_key: None,
        "capacity_retry": 0,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class ModelProfileTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="model-profile-isolated-")
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name)
        patch = mock.patch.dict(os.environ, {
            "HOME": str(home), "CODEX_HOME": str(home / "codex"),
            "CLAUDE_CONFIG_DIR": str(home / "claude"),
            "OPENCODE_CONFIG_DIR": str(home / "opencode"),
            "HEARTING_MODEL_CONFIG_HOME": str(home / "model-config"),
            "XDG_CONFIG_HOME": str(home / "config"),
        })
        patch.start()
        self.addCleanup(patch.stop)

    def test_pair_rotation_uses_declared_profiles_and_model_identity(self):
        for adapter in ("claude", "codex", "opencode"):
            config = PROFILE.load_config(ROOT / "adapters" / adapter / "config" / "models.conf")

            if adapter == "opencode":
                config["CFG_MODEL_PROFILE_DEEP"] = "model/fixture/deep:xhigh"
            result = PROFILE.pair_model_rotation(adapter, config, "deep", "opus")
            self.assertIsNotNone(result, adapter)
            self.assertNotEqual(result["model"], "opus")
            self.assertIn(result["profile"], ("balanced-deep", "balanced", "light"))

    def test_pair_rotation_skips_same_model_profiles_and_does_not_enter_top(self):
        config = PROFILE.load_config(ROOT / "adapters" / "claude" / "config" / "models.conf")
        deep_model = PROFILE.resolve_profile_values("claude", config, "deep")["model"]
        result = PROFILE.pair_model_rotation("claude", config, "deep", deep_model)
        self.assertIsNotNone(result)
        self.assertEqual(result["profile"], "balanced")
        self.assertNotEqual(result["model"], deep_model)

    def test_pair_rotation_returns_none_when_all_lower_profiles_match(self):
        config = PROFILE.load_config(ROOT / "adapters" / "claude" / "config" / "models.conf")
        model = PROFILE.resolve_profile_values("claude", config, "deep")["model"]
        for profile in ("balanced-deep", "balanced", "light"):
            key = "CFG_MODEL_PROFILE_" + profile.upper().replace("-", "_")
            config[key] = "opus:medium"
        result = PROFILE.pair_model_rotation("claude", config, "deep", model)
        self.assertIsNone(result)

    def demand(self, judgment="predetermined", scope="short-local", **extra):
        value = {
            "schema_version": 1,
            "judgment_requirement": judgment,
            "execution_scope": scope,
            "judgment_reason": "approved judgment boundary",
            "execution_reason": "bounded execution scope",
            "evidence_refs": ["fixture:sd-88"],
        }
        value.update(extra)
        return value

    def test_two_axis_matrix_and_independent_floors(self):
        expected = {
            ("predetermined", "short-local"): "light",
            ("predetermined", "extended-multistep"): "balanced",
            ("important", "short-local"): "balanced-deep",
            ("important", "extended-multistep"): "balanced-deep",
            ("difficult-uncertain", "short-local"): "deep",
            ("difficult-uncertain", "extended-multistep"): "deep",
        }
        for axes, profile in expected.items():
            with self.subTest(axes=axes):
                result = PROFILE.resolve_profile_demand(self.demand(*axes))
                self.assertEqual(result["resolved_profile"], profile)
                self.assertTrue(result["demand_digest"])
        for axes in expected:
            for profile in PROFILE.PORTABLE_PROFILES:
                row = PROFILE.resolve_profile_demand(self.demand(*axes), explicit_profile=profile)
                self.assertEqual(row["resolved_profile"], profile)
                PROFILE.validate_profile_selection(row, self.demand(*axes), profile=profile)
        result = PROFILE.resolve_profile_demand(
            self.demand("important"), explicit_profile="deep"
        )
        self.assertIn("additional", result["reason"])

    def test_context_budget_is_independent_of_profile_model_and_effort(self):
        for adapter in ("claude", "codex", "opencode"):
            path = ROOT / "adapters" / adapter / "config" / "models.conf"
            values = PROFILE.load_config(path)
            values["CFG_MODEL_CONTEXT_WINDOW"] = "600000"
            for name in ("deep", "balanced-deep", "balanced", "light", "mini", "top"):
                with self.subTest(adapter=adapter, profile=name):
                    if adapter == "opencode" and name in ("deep", "top"):
                        with self.assertRaises(PROFILE.ProfileNotSet):
                            PROFILE.resolve_profile_values(adapter, values, name)
                        continue
                    resolved = PROFILE.resolve_profile_values(adapter, values, name)
                    self.assertEqual(resolved["context_window"], "600000")
                    self.assertEqual(resolved["context_window_source"], "configured")
            values.pop("CFG_MODEL_CONTEXT_WINDOW")
            resolved = PROFILE.resolve_profile_values(adapter, values, "light")
            self.assertEqual(resolved["context_window"], "800000")
            self.assertEqual(resolved["context_window_source"], "default")

    def test_demand_reasons_and_axes_are_sealed(self):
        base = PROFILE.resolve_profile_demand(self.demand("important"))
        changed = PROFILE.resolve_profile_demand(
            self.demand("important", judgment_reason="new approved reason")
        )
        self.assertNotEqual(base["demand_digest"], changed["demand_digest"])
        for field, value in (("execution_scope", "unknown"), ("evidence_refs", [])):
            with self.subTest(field=field), self.assertRaises(PROFILE.ModelProfileError):
                PROFILE.resolve_profile_demand(self.demand("important", **{field: value}))

    def test_malformed_cfg_declarations_fail_loudly(self):
        cases = {
            "missing equals": "CFG_MODEL_PROFILE_GRANULARITY\n",
            "invalid key": "CFG_model_profile=full\n",
            "empty value": "CFG_MODEL_PROFILE_GRANULARITY=\n",
            "unsafe value": "CFG_MODEL_PROFILE_GRANULARITY=full+collapsed\n",
        }
        for label, config_text in cases.items():
            with tempfile.NamedTemporaryFile(
                "w", suffix=".conf", delete=False
            ) as handle:
                handle.write(config_text)
                path = handle.name
            try:
                with self.subTest(label=label), self.assertRaises(
                    PROFILE.ModelProfileError
                ) as caught:
                    PROFILE.load_config(path)
                self.assertIn("line 1", str(caught.exception))
            finally:
                Path(path).unlink()

    def test_unrelated_non_cfg_lines_remain_ignored(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as handle:
            handle.write("not a declaration\nOTHER=value\nCFG_MODEL_PROFILE_GRANULARITY=full\n")
            path = handle.name
        try:
            self.assertEqual(
                PROFILE.load_config(path),
                {"CFG_MODEL_PROFILE_GRANULARITY": "full"},
            )
        finally:
            Path(path).unlink()

    @staticmethod
    def _declared_point(config, profile):
        """Independent derivation of a profile's operating point from the raw
        CFG_ keys (tier -> CFG_TIER_<TIER>_MODEL / _EFFORT|_VARIANT), so the
        expectation follows the shipped file instead of a literal table."""
        return declared_point(config, profile)

    @staticmethod
    def _reachable_models(adapter, config):
        """Every concrete model this config can put in front of a worker: the declared
        tier models plus each of the five profiles' resolved model. A profile may name a
        model directly (`model/<id>:budget`), so scanning `CFG_TIER_*_MODEL` alone leaves
        a hole an edit can walk through (review MA-2a). Resolution goes through the values
        already parsed here, not through a second read of the file — one value, one source.
        """
        models = {value for key, value in config.items()
                  if key.endswith("_MODEL") and key != "CFG_TIER_TOP_MODEL"}
        for profile in ("deep", "balanced-deep", "balanced", "light", "mini"):
            models.add(PROFILE.resolve_profile_values(adapter, config, profile)["model"])
        return models

    @staticmethod
    def _restricted(model, aliases):
        """The launch-surface decision itself: `model_config.restricted_model`, which
        matches a hyphenated vendor id whole and a bare alias as one token."""
        return model_config.restricted_model(model, aliases)

    def test_shipped_main_only_policy_and_failover_remain_enforced(self):
        for adapter in ("claude", "codex"):
            config = PROFILE.load_config(ROOT / "adapters" / adapter / "config" / "models.conf")
            restricted = config["CFG_MAIN_SESSION_ONLY_MODELS"].split()
            top = PROFILE.resolve_profile_values(adapter, config, "top")
            self.assertTrue(self._restricted(top["model"], restricted))
            self.assertEqual([m for m in self._reachable_models(adapter, config)
                              if self._restricted(m, restricted)], [])
            cascade = [entry.split(":", 1)[0] for entry in config["CFG_TIER_DEEP_FAILOVER_CASCADE"].split()]
            self.assertEqual([m for m in cascade if self._restricted(m, restricted)], [])
            self.assertEqual(config["CFG_TIER_DEEP_FAILOVER"], "light")
            points = [self._declared_point(config, name)
                      for name in ("deep", "balanced-deep", "balanced", "light", "mini")]
            self.assertEqual(len(set(points)), 5)

    def test_shipped_profile_operating_points(self):
        expected = {
            "claude": (("fable", "xhigh"), ("opus", "xhigh"), ("opus", "high"),
                       ("sonnet", "high"), ("claude-haiku-5-5", "xhigh"), ("claude-haiku-5-5", "high")),
            "codex": (("gpt-6.3-astra", "xhigh"), ("gpt-6.2-sol", "max"), ("gpt-6.2-sol", "xhigh"),
                      ("gpt-6.1-terra", "xhigh"), ("gpt-6.1-terra", "high"), ("gpt-6-luna", "high")),
            "opencode": (None, None, ("opencode-go/muse-ember-1.1", "max"),
                         ("opencode-go/muse-ember-1.1", "max"), ("opencode-go/deepseek-v4.1-flash", "max"),
                         ("opencode-go/deepseek-v4.1-flash", "high")),
        }
        for adapter, points in expected.items():
            path = ROOT / "adapters" / adapter / "config" / "models.conf"
            for profile, point in zip(("top", "deep", "balanced-deep", "balanced", "light", "mini"), points):
                with self.subTest(adapter=adapter, profile=profile):
                    if point is None:
                        with self.assertRaises(PROFILE.ProfileNotSet):
                            PROFILE.resolve_profile(adapter, path, profile)
                    else:
                        resolved = PROFILE.resolve_profile(adapter, path, profile)
                        self.assertEqual((resolved["model"], resolved["budget"]), point)

    def test_portable_profiles_resolve_to_declared_adapter_budgets(self):
        claude_config = PROFILE.load_config(ROOT / "adapters" / "claude" / "config" / "models.conf")
        codex_config = PROFILE.load_config(ROOT / "adapters" / "codex" / "config" / "models.conf")
        expected = {
            # Five profiles use the configured judgment and execution budgets.
            # Claude expectations derive from the shipped config (the user's
            # runtime mapping is the shipped default, 2026-09-09); the concrete
            # contract itself is asserted in
            # test_claude_shipped_default_is_the_user_profile_mapping.
            "claude": {
                profile: self._declared_point(claude_config, profile)
                for profile in ("deep", "balanced-deep", "balanced", "light", "mini")
            },
            # Codex expectations derive from its shipped config for the same
            # reason as Claude's; the concrete contract is asserted in
            # test_codex_shipped_default_is_the_user_profile_mapping.
            "codex": {
                profile: self._declared_point(codex_config, profile)
                for profile in ("deep", "balanced-deep", "balanced", "light", "mini")
            },
            # OpenCode deep is off; the remaining portable profiles are explicit.
            "opencode": {profile: self._declared_point(
                PROFILE.load_config(ROOT / "adapters" / "opencode" / "config" / "models.conf"), profile)
                for profile in ("balanced-deep", "balanced", "light", "mini")},
        }
        for adapter, profiles in expected.items():
            for profile, pair in profiles.items():
                with self.subTest(adapter=adapter, profile=profile):
                    resolved = PROFILE.resolve_profile(
                        adapter,
                        ROOT / "adapters" / adapter / "config" / "models.conf",
                        profile,
                    )
                    self.assertEqual((resolved["model"], resolved["budget"]), pair)

    def test_route_profile_is_primary_and_preserves_semantic_role(self):
        for adapter, wrapper in WRAPPERS.items():
            with self.subTest(adapter=adapter):
                resolved = wrapper.resolve_model_settings(args(adapter, "balanced-deep"))
                self.assertEqual(resolved["source"], "profile")
                self.assertEqual(resolved["role"], "fast implementer")
                self.assertEqual(resolved["profile"], "balanced-deep")
                self.assertNotEqual(resolved["model"], "inherit")

    def test_claude_light_uses_haiku_and_the_higher_profiles_keep_their_models(self):
        path = ROOT / "adapters" / "claude" / "config" / "models.conf"
        for profile, point in {
            "light": ("claude-haiku-5-5", "xhigh"),
            "balanced": ("sonnet", "high"),
            "balanced-deep": ("opus", "high"),
            "deep": ("opus", "xhigh"),
            "top": ("fable", "xhigh"),
        }.items():
            with self.subTest(profile=profile):
                resolved = PROFILE.resolve_profile("claude", path, profile)
                self.assertEqual((resolved["model"], resolved["budget"]), point)

    def test_runtime_profile_prefers_complete_user_config(self):
        adapter = "codex"
        shipped = (ROOT / "adapters" / adapter / "config" / "models.conf").read_text()
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            user = home / "agent-config" / "models.conf"
            user.parent.mkdir()
            # Replace the line whatever the shipped model is, so a model refresh
            # cannot silently turn this into a no-op edit.
            user.write_text(
                re.sub(r"(?m)^CFG_MODEL_PROFILE_DEEP=.*$", "CFG_MODEL_PROFILE_DEEP=model/user/deep:max", shipped, count=1)
            )
            resolved, receipt = PROFILE.resolve_runtime_profile(
                adapter, "deep", runtime=home, source_root=ROOT
            )
            self.assertEqual(resolved["model"], "user/deep")
            self.assertEqual(receipt.source, "user")

    def test_owner_profile_does_not_need_a_stage_role(self):
        for adapter, wrapper in WRAPPERS.items():
            with self.subTest(adapter=adapter):
                resolved = wrapper.resolve_model_settings(args(
                    adapter, "balanced-deep" if adapter == "opencode" else "deep", dispatch_depth=1, worker_type="owner", model_role=None
                ))
                self.assertEqual(resolved["role"], "_kernel/owner")
                self.assertEqual(resolved["profile"], "balanced-deep" if adapter == "opencode" else "deep")

    def test_mini_is_denied_for_registered_substantive_topology(self):
        for adapter, wrapper in WRAPPERS.items():
            with self.subTest(adapter=adapter), self.assertRaises(wrapper.ModelSelectionError) as caught:
                wrapper.resolve_model_settings(args(adapter, "mini"))
            self.assertEqual(caught.exception.reason, "invalid-dispatch-model-profile")

    def test_concrete_override_requires_checked_capacity_retry(self):
        cases = {
            "claude": {"model": "synthetic-claude-model", "effort": "medium"},
            "codex": {"model": "synthetic-codex-model", "reasoning": "medium"},
            "opencode": {"model": "synthetic-opencode/model", "variant": "runtime-default"},
        }
        for adapter, concrete in cases.items():
            wrapper = WRAPPERS[adapter]
            with self.subTest(adapter=adapter), self.assertRaises(wrapper.ModelSelectionError) as caught:
                wrapper.resolve_model_settings(args(adapter, "balanced-deep" if adapter == "opencode" else "deep", **concrete))
            self.assertEqual(caught.exception.reason, "model-profile-override-forbidden")
            resolved = wrapper.resolve_model_settings(
                args(adapter, "balanced-deep" if adapter == "opencode" else "deep", capacity_retry=1, **concrete)
            )
            self.assertEqual(resolved["source"], "profile+capacity")
            shipped = model_config.parse_config(model_config.shipped_path(adapter, source_root=ROOT))
            self.assertEqual(resolved["context_window"], shipped[model_config.CONTEXT_WINDOW_KEY])
            self.assertEqual(resolved["model"], concrete["model"])

    def test_context_fields_survive_role_explicit_pin_and_capacity_selection(self):
        budget_key = {"claude": "effort", "codex": "reasoning", "opencode": "variant"}
        for adapter, wrapper in WRAPPERS.items():
            def attach(settings, _harness, *, error):
                settings["context_window"] = "600000"
                settings["context_window_source"] = "configured"
                return settings

            with self.subTest(adapter=adapter), mock.patch.object(
                    wrapper.WRAPPER_COMMON, "attach_context_window", side_effect=attach):
                profile = wrapper.resolve_model_settings(args(adapter, "balanced-deep" if adapter == "opencode" else "deep"))
                role = wrapper.resolve_model_settings(args(
                    adapter, "balanced-deep" if adapter == "opencode" else "deep", model_profile=None, model_role="fast implementer"))
                explicit = wrapper.resolve_model_settings(args(
                    adapter, "balanced-deep" if adapter == "opencode" else "deep", model_profile=None, model_role=None,
                    model="vendor/explicit-model", **{budget_key[adapter]: "high"}))
                capacity = wrapper.resolve_model_settings(args(
                    adapter, "balanced-deep" if adapter == "opencode" else "deep", model="vendor/capacity-model",
                    **{budget_key[adapter]: "high", "capacity_retry": 1}))
                with mock.patch.object(wrapper, "route_selection_pin", return_value={
                        "status": "applied", "model": "vendor/pinned-model", "effort": "xhigh"}):
                    pin = wrapper.resolve_model_settings(args(adapter, "balanced-deep" if adapter == "opencode" else "deep"))
                    pin_capacity = wrapper.resolve_model_settings(args(
                        adapter, "balanced-deep" if adapter == "opencode" else "deep", model="vendor/retry-model",
                        **{budget_key[adapter]: "high", "capacity_retry": 1}))
                for resolved in (profile, role, explicit, capacity, pin, pin_capacity):
                    self.assertEqual(resolved["context_window"], "600000")
                    self.assertEqual(resolved["context_window_source"], "configured")
                self.assertEqual(profile["source"], "profile")
                self.assertEqual(role["source"], "role")
                self.assertEqual(explicit["source"], "explicit")
                self.assertEqual(capacity["source"], "profile+capacity")
                self.assertEqual(pin["source"], "pin")
                self.assertEqual(pin_capacity["source"], "pin+capacity")

    def test_claude_launch_budget_overrides_stale_env_without_changing_hook_settings(self):
        wrapper = WRAPPERS["claude"]
        env = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000",
               "CLAUDE_CONFIG_DIR": "/runtime/claude",
               "CLAUDE_HOOK_SETTINGS": '{"PreToolUse":["user-guard"]}'}
        result = wrapper.apply_context_window_environment(
            env, {"context_window": "600000"})
        self.assertIs(result, env)
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "600000")
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/runtime/claude")
        self.assertEqual(env["CLAUDE_HOOK_SETTINGS"], '{"PreToolUse":["user-guard"]}')
    def test_opencode_shipped_deep_is_off_and_balanced_deep_is_exact(self):
        conf = ROOT / "adapters" / "opencode" / "config" / "models.conf"
        balanced = PROFILE.resolve_profile("opencode", conf, "balanced-deep")
        self.assertEqual((balanced["model"], balanced["budget"], balanced["granularity"]),
                         ("opencode-go/muse-ember-1.1", "max", "full"))
        with self.assertRaises(PROFILE.ProfileNotSet):
            PROFILE.resolve_profile("opencode", conf, "deep")
        self.assertNotIn("CFG_TIER_DEEP_MODEL", PROFILE.load_config(conf))

    def test_per_profile_granularity_key_supports_typed_demotion(self):
        # Mechanism guard for CFG_MODEL_PROFILE_GRANULARITY_<PROFILE>: an adapter
        # with a vacant tier may demote a profile and record it per-profile
        # without touching the file-wide granularity value.
        import os
        import tempfile
        conf_text = (
            "CFG_TIER_BALANCED_DEEP_MODEL=opencode-go/glm-5.2\n"
            "CFG_TIER_BALANCED_DEEP_VARIANT=runtime-default\n"
            "CFG_TIER_LIGHT_MODEL=opencode-go/deepseek-v4-flash\n"
            "CFG_TIER_LIGHT_VARIANT=runtime-default\n"
            "CFG_TIER_MINI_MODEL=opencode-go/deepseek-v4-flash\n"
            "CFG_TIER_MINI_VARIANT=runtime-default\n"
            "CFG_MODEL_PROFILE_DEEP=balanced-deep:runtime-default\n"
            "CFG_MODEL_PROFILE_BALANCED_DEEP=balanced-deep:runtime-default\n"
            "CFG_MODEL_PROFILE_LIGHT=light:runtime-default\n"
            "CFG_MODEL_PROFILE_MINI=mini:runtime-default\n"
            "CFG_MODEL_PROFILE_GRANULARITY=exact\n"
            "CFG_MODEL_PROFILE_GRANULARITY_DEEP=deep-vacant-demoted-to-balanced-deep\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as handle:
            handle.write(conf_text)
            path = handle.name
        try:
            deep = PROFILE.resolve_profile("opencode", path, "deep")
            self.assertEqual(deep["tier"], "balanced-deep")
            self.assertEqual(deep["model"], "opencode-go/glm-5.2")
            self.assertEqual(deep["granularity"], "deep-vacant-demoted-to-balanced-deep")
            balanced = PROFILE.resolve_profile("opencode", path, "balanced-deep")
            self.assertEqual(balanced["granularity"], "exact")
        finally:
            os.unlink(path)

    def test_claude_codex_granularity_unaffected_by_per_profile_key(self):
        for adapter, expected in {"claude": "full", "codex": "full"}.items():
            conf = ROOT / "adapters" / adapter / "config" / "models.conf"
            for profile in ("deep", "balanced-deep"):
                with self.subTest(adapter=adapter, profile=profile):
                    resolved = PROFILE.resolve_profile(adapter, conf, profile)
                    self.assertEqual(resolved["granularity"], expected)

    def test_opencode_passes_a_declared_variant_and_omits_runtime_default(self):
        wrapper = WRAPPERS["opencode"]

        def command_for(resolved):
            with tempfile.TemporaryDirectory() as temp_dir, \
                 mock.patch.dict("os.environ", {"OPENCODE_RUNTIME_VERSION": "1.19.0"}):
                return wrapper.shell_command(
                    argparse.Namespace(
                        resolved_model_settings=resolved,
                        worktree=temp_dir,
                        agent="build",
                    ),
                    Path(temp_dir) / "prompt.txt",
                    Path(temp_dir) / "worker.log",
                )

        resolved = wrapper.resolve_model_settings(args("opencode", "balanced-deep"))
        command = command_for(resolved)
        self.assertIn("--model", command)
        self.assertIn(f"--variant {resolved['variant']}", command)
        # `runtime-default` (a user copy that declares no variant) is still omitted.
        command = command_for({**resolved, "variant": "runtime-default"})
        self.assertIn("--model", command)
        self.assertNotIn("--variant", command)

    def test_opencode_v2_encodes_a_declared_variant_and_omits_runtime_default(self):
        wrapper = WRAPPERS["opencode"]

        def command_for(variant):
            with tempfile.TemporaryDirectory() as temp_dir, \
                 mock.patch.dict("os.environ", {"OPENCODE_RUNTIME_VERSION": "2.0.32"}):
                command = wrapper.shell_command(
                    argparse.Namespace(
                        resolved_model_settings={"source": "profile", "model": "fixture/model",
                                                 "variant": variant},
                        worktree=temp_dir,
                        agent="build",
                    ),
                    Path(temp_dir) / "prompt.txt",
                    Path(temp_dir) / "worker.log",
                )
                return shlex.split(command)

        command = command_for("xhigh")
        self.assertIn("fixture/model#xhigh", command)
        self.assertNotIn("--variant", command)
        command = command_for("runtime-default")
        self.assertIn("fixture/model", command)
        self.assertNotIn("fixture/model#runtime-default", command)
        self.assertNotIn("--variant", command)


class TopExceptionProfileTest(unittest.TestCase):
    """The `top` exception profile (2026-09-09 사용자 결정): one door above deep."""

    def demand(self, judgment):
        return {"schema_version": 1, "judgment_requirement": judgment, "execution_scope": "short-local",
                "judgment_reason": "final review of a structural hook change", "execution_reason": "one review",
                "evidence_refs": ["DESIGN.md"]}

    def test_top_is_known_but_not_portable(self):
        self.assertNotIn("top", PROFILE.PORTABLE_PROFILES)
        self.assertIn("top", PROFILE.KNOWN_PROFILES)
        self.assertEqual(PROFILE.EXCEPTION_PROFILES, ("top",))

    def test_each_adapter_declares_top_and_opencode_collapses_typed(self):
        for adapter in ("claude", "codex", "opencode"):
            with self.subTest(adapter=adapter):
                config = PROFILE.load_config(ROOT / "adapters" / adapter / "config" / "models.conf")
                if adapter == "opencode":
                    with self.assertRaises(PROFILE.ProfileNotSet):
                        PROFILE.resolve_profile_values(adapter, config, "top")
                    continue
                resolved = PROFILE.resolve_profile(
                    adapter, ROOT / "adapters" / adapter / "config" / "models.conf", "top")
                declared = declared_point(config, "top")
                self.assertEqual((resolved["model"], resolved["budget"]), declared)
                self.assertEqual(resolved["tier"], config["CFG_MODEL_PROFILE_TOP"].split(":", 1)[0])
                self.assertEqual(resolved["granularity"], config.get("CFG_MODEL_PROFILE_GRANULARITY_TOP",
                                                                       config.get("CFG_MODEL_PROFILE_GRANULARITY")))

    def test_an_undeclared_top_profile_is_refused_typed_never_derived(self):
        config = PROFILE.load_config(ROOT / "adapters" / "claude" / "config" / "models.conf")
        without = {k: v for k, v in config.items() if not k.endswith("_TOP")}
        with self.assertRaises(PROFILE.ModelProfileError) as refused:
            PROFILE.resolve_profile_values("claude", without, "top")
        self.assertEqual(refused.exception.reason, "profile-top-undeclared")

    def test_opencode_omitted_top_uses_installed_balanced_deep_collapse_without_mutation(self):
        config = PROFILE.load_config(ROOT / "adapters" / "opencode" / "config" / "models.conf")
        without = {k: v for k, v in config.items() if not k.endswith("_TOP")}
        without["CFG_TIER_BALANCED_DEEP_MODEL"] = "private-provider/custom-model"
        without["CFG_MODEL_PROFILE_DEEP"] = "model/retired-provider/previous:high"
        before = dict(without)
        resolved = PROFILE.resolve_profile_values("opencode", without, "top")
        balanced_deep = PROFILE.resolve_profile_values("opencode", without, "balanced-deep")
        self.assertEqual((resolved["model"], resolved["budget"]),
                         (balanced_deep["model"], balanced_deep["budget"]))
        self.assertEqual(resolved["profile"], "top")
        self.assertEqual(resolved["granularity"], "collapsed-top-to-balanced-deep")
        self.assertEqual(without, before)

    def test_opencode_explicit_top_is_preserved_and_invalid_top_still_is_invalid(self):
        config = PROFILE.load_config(ROOT / "adapters" / "opencode" / "config" / "models.conf")
        config["CFG_MODEL_PROFILE_TOP"] = "model/private-provider/explicit:xhigh"
        self.assertEqual(PROFILE.resolve_profile_values("opencode", config, "top")["model"],
                         "private-provider/explicit")
        config["CFG_MODEL_PROFILE_TOP"] = ""
        with self.assertRaises(PROFILE.ModelProfileError):
            PROFILE.resolve_profile_values("opencode", config, "top")

    def test_explicit_top_never_comes_from_the_matrix(self):
        for judgment in ("predetermined", "important", "difficult-uncertain"):
            row = PROFILE.resolve_profile_demand(self.demand(judgment), explicit_profile="top")
            self.assertEqual((row["resolved_profile"], row["source"], row["reason"]),
                             ("top", "explicit", "explicit-top-exception"))
            PROFILE.validate_profile_selection(row, self.demand(judgment), profile="top")
            self.assertNotEqual(PROFILE.resolve_profile_demand(self.demand(judgment))["resolved_profile"], "top")
        row = PROFILE.resolve_profile_demand(None, explicit_profile="top")
        self.assertEqual(row["source"], "explicit")
        PROFILE.validate_profile_selection(row, profile="top")

    def test_top_is_limited_to_a_registered_depth_one_owner(self):
        PROFILE.validate_registered_profile("top", registered_worker=True, dispatch_depth=1, worker_type="owner")
        for kwargs in (dict(registered_worker=True, dispatch_depth=1, worker_type="stage"),
                       dict(registered_worker=True, dispatch_depth=1, worker_type="review"),
                       dict(registered_worker=True, dispatch_depth=2, worker_type="owner"),
                       dict(registered_worker=True, dispatch_depth=2, worker_type="support"),
                       dict(registered_worker=False, dispatch_depth=2, worker_type="stage"),
                       dict(registered_worker=True, dispatch_depth=3, worker_type="stage"),
                       dict(registered_worker=False, dispatch_depth=1, worker_type="owner"),
                       dict(registered_worker=True, dispatch_depth=1, worker_type="support")):
            with self.subTest(**kwargs), self.assertRaises(PROFILE.ModelProfileError) as refused:
                PROFILE.validate_registered_profile("top", **kwargs)
            self.assertEqual(refused.exception.reason, "profile-top-depth-forbidden")

    def test_a_registered_depth_two_stage_or_review_worker_passes_the_depth_check(self):
        # 2026-11-23: the depth check admits the class; `require_top_route` decides per node.
        for worker_type in ("stage", "review"):
            PROFILE.validate_registered_profile(
                "top", registered_worker=True, dispatch_depth=2, worker_type=worker_type)

    def _stage_route(self, tmp, **over):
        route = {"owner_model_profile": "deep", "effective_intensity": "strong",
                 "explicit_profiles": {"inspect": "top"},
                 "nodes": [{"id": "inspect", "kind": "pipeline-stage", "dispatch_depth": 2, "model_profile": "top"},
                           {"id": "report", "kind": "pipeline-stage", "dispatch_depth": 2, "model_profile": "deep"}]}
        route.update(over)
        # one file per route: the refusal table below builds every route before it checks any
        path = tmp / f"stage-route-{len(list(tmp.glob('stage-route-*.json')))}.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        return str(path)

    def test_a_stage_worker_holds_top_only_for_the_node_the_route_sealed_by_name_at_strong_and_above(self):
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        for worker_type in ("stage", "review"):
            for intensity in ("strong", "thorough", "adversarial"):
                PROFILE.require_top_route(self._stage_route(tmp, effective_intensity=intensity), profile="top",
                                          node="inspect", worker_type=worker_type)
        refused = {
            "lower intensity (an old route)": self._stage_route(tmp, effective_intensity="standard"),
            "no intensity": self._stage_route(tmp, effective_intensity=None),
            "not named by the person": self._stage_route(tmp, explicit_profiles={}),
            "named for another node": self._stage_route(tmp, explicit_profiles={"report": "top"}),
            "node sealed something else": self._stage_route(tmp, nodes=[
                {"id": "inspect", "kind": "pipeline-stage", "dispatch_depth": 2, "model_profile": "deep"}]),
            "a fan-out leg (launches as support)": self._stage_route(tmp, nodes=[
                {"id": "inspect", "kind": "map-worker", "dispatch_depth": 2, "model_profile": "top"}]),
            "a node with no kind": self._stage_route(tmp, nodes=[
                {"id": "inspect", "dispatch_depth": 2, "model_profile": "top"}]),
            "node at depth 1": self._stage_route(tmp, nodes=[
                {"id": "inspect", "kind": "pipeline-stage", "dispatch_depth": 1, "model_profile": "top"}]),
            "only the owner sealed top": self._stage_route(
                tmp, owner_model_profile="top", explicit_profiles={},
                nodes=[{"id": "inspect", "kind": "pipeline-stage", "dispatch_depth": 2, "model_profile": "deep"}]),
        }
        for label, path in refused.items():
            with self.subTest(label), self.assertRaises(PROFILE.ModelProfileError) as mismatch:
                PROFILE.require_top_route(path, profile="top", node="inspect", worker_type="stage")
            self.assertEqual(mismatch.exception.reason, "profile-top-route-mismatch")
        with self.assertRaises(PROFILE.ModelProfileError) as no_node:
            PROFILE.require_top_route(self._stage_route(tmp), profile="top", worker_type="stage")
        self.assertEqual(no_node.exception.reason, "profile-top-route-mismatch")
        with self.assertRaises(PROFILE.ModelProfileError) as unknown:
            PROFILE.require_top_route(self._stage_route(tmp), profile="top", node="ghost", worker_type="stage")
        self.assertEqual(unknown.exception.reason, "profile-top-route-mismatch")
        with self.assertRaises(PROFILE.ModelProfileError) as no_route:
            PROFILE.require_top_route(None, profile="top", node="inspect", worker_type="stage")
        self.assertEqual(no_route.exception.reason, "profile-top-route-required")
        # the owner and frame doors are unchanged by the new class
        PROFILE.require_top_route(self._stage_route(tmp, owner_model_profile="top"), profile="top", worker_type="owner")

    def test_top_stage_intensity_is_strong_and_above_only(self):
        self.assertEqual([i for i in ("direct", "quick", "standard", "strong", "thorough", "adversarial", None, "")
                          if PROFILE.top_stage_intensity(i)], ["strong", "thorough", "adversarial"])

    def test_top_requires_the_route_that_sealed_it(self):
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        PROFILE.require_top_route(None, profile="deep")  # other profiles need no route
        with self.assertRaises(PROFILE.ModelProfileError) as refused:
            PROFILE.require_top_route(None, profile="top")
        self.assertEqual(refused.exception.reason, "profile-top-route-required")
        route = tmp / "route.json"
        route.write_text('{"owner_model_profile": "balanced-deep"}', encoding="utf-8")
        with self.assertRaises(PROFILE.ModelProfileError) as mismatch:
            PROFILE.require_top_route(str(route), profile="top")
        self.assertEqual(mismatch.exception.reason, "profile-top-route-mismatch")
        route.write_text('{"owner_model_profile": "top"}', encoding="utf-8")
        PROFILE.require_top_route(str(route), profile="top")
        with self.assertRaises(PROFILE.ModelProfileError) as unreadable:
            PROFILE.require_top_route(str(tmp / "absent.json"), profile="top")
        self.assertEqual(unreadable.exception.reason, "profile-top-route-required")

    def test_a_named_node_is_checked_against_its_own_seal_not_the_owners(self):
        # The frame anchor reaches `top` while its owner sits at `deep`, so
        # checking the owner's seal for it would refuse a correctly compiled
        # route. `node=None` must keep meaning "check the owner".
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        route = tmp / "route.json"
        route.write_text(json.dumps({
            "owner_model_profile": "deep",
            "nodes": [{"id": "frame", "model_profile": "top"},
                      {"id": "frame-alternative", "model_profile": "deep"}],
        }), encoding="utf-8")
        # The node's own seal admits it.
        PROFILE.require_top_route(str(route), profile="top", node="frame")
        # The owner's seal is `deep`, so the owner door is still shut.
        with self.assertRaises(PROFILE.ModelProfileError) as owner_door:
            PROFILE.require_top_route(str(route), profile="top")
        self.assertEqual(owner_door.exception.reason, "profile-top-route-mismatch")
        # A node that exists but sealed something else is refused as a
        # mismatch, not silently admitted by its sibling's seal.
        with self.assertRaises(PROFILE.ModelProfileError) as sibling:
            PROFILE.require_top_route(str(route), profile="top", node="frame-alternative")
        self.assertEqual(sibling.exception.reason, "profile-top-route-mismatch")
        # A node the route never declared is a wiring bug and says so.
        with self.assertRaises(PROFILE.ModelProfileError) as unknown:
            PROFILE.require_top_route(str(route), profile="top", node="frame-contrarian")
        self.assertEqual(unknown.exception.reason, "profile-top-route-node-unknown")
        # Non-top profiles still need no route at all, node or not.
        PROFILE.require_top_route(None, profile="deep", node="frame")


class LowerLaunchSelectionReceiptTest(unittest.TestCase):
    """D2 seam: a node stays sealed at `top`; a launch at another profile passes `selection_receipt` only
    as the exact replacement a verified transition names. The claim itself is proven by
    `dispatch_replacement.read_profile_transition` (covered in dispatch_replacement.test.py and the
    per-adapter end-to-end cases); here the reader is the variable."""

    TRANSITION = {"from": "top", "to": "deep", "reason": "capacity", "ordinal": 1, "origin": "frame-rule"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        selection = PROFILE.resolve_profile_demand(None, explicit_profile="top")
        route = {"route_id": "rt-x", "route_hash": "sha256:x", "profile_selection_contract_version": 1,
                 "nodes": [{"id": "frame", "model_profile": "top", "profile_demand": None,
                            "profile_selection": selection}]}
        self.path = Path(self.tmp.name) / "route.json"
        self.path.write_text(json.dumps(route))
        self.selection = selection

    def launch(self, profile, **overrides):
        values = dict(route_file=str(self.path), route_node="frame", automatic_retry_of="att-source",
                      attempt_id="att-replacement", jobs="/tmp/never-read-jobs.log",
                      resolved_model_settings={"profile": profile})
        values.update(overrides)
        return argparse.Namespace(**values)

    def receipt(self, profile, reader, **overrides):
        from unittest import mock
        with mock.patch("dispatch_replacement.read_profile_transition", reader) as read:
            return PROFILE.selection_receipt(self.launch(profile, **overrides)), read

    def test_the_sealed_profile_never_asks_for_a_transition(self):
        from unittest import mock
        receipt, read = self.receipt("top", mock.Mock(side_effect=AssertionError("asked")))
        read.assert_not_called()
        self.assertEqual(receipt["profile_selection_source"], "explicit")

    def test_a_verified_transition_admits_the_lower_launch_and_keeps_the_sealed_selection(self):
        from unittest import mock
        receipt, read = self.receipt("deep", mock.Mock(return_value=dict(self.TRANSITION)))
        read.assert_called_once_with("/tmp/never-read-jobs.log", route=mock.ANY, node="frame",
                                    attempt_id="att-replacement")
        self.assertEqual(read.call_args.kwargs["route"]["route_id"], "rt-x")
        self.assertEqual(receipt["profile_selection_source"], "explicit")
        self.assertEqual(receipt["profile_selection_digest"], PROFILE._digest(self.selection))

    def test_a_lower_launch_without_a_verified_claim_is_refused(self):
        from unittest import mock
        cases = {
            "no claim": dict(reader=mock.Mock(return_value=None)),
            "claim for another target": dict(reader=mock.Mock(return_value={**self.TRANSITION, "to": "balanced-deep"})),
            "not an automatic retry": dict(reader=mock.Mock(return_value=dict(self.TRANSITION)),
                                           automatic_retry_of=None),
            "no registry named": dict(reader=mock.Mock(return_value=dict(self.TRANSITION)), jobs=None),
        }
        for label, case in cases.items():
            with self.subTest(label), self.assertRaises(PROFILE.ModelProfileError) as refused:
                self.receipt("deep", case.pop("reader"), **case)
            self.assertEqual(refused.exception.reason, "profile-selection-mismatch")

    def test_a_claim_that_fails_its_proof_refuses_typed(self):
        import dispatch_contract as DC
        from unittest import mock
        reader = mock.Mock(side_effect=DC.DispatchContractError("replacement-not-silent-death"))
        with self.assertRaises(PROFILE.ModelProfileError) as refused:
            self.receipt("deep", reader)
        self.assertEqual(refused.exception.reason, "profile-selection-mismatch")

    def test_verified_pair_context_keeps_the_seal_and_emits_diversity_receipt(self):
        selection = PROFILE.resolve_profile_demand(None, explicit_profile="balanced-deep")
        route = {"route_id": "rt-pair", "route_hash": "sha256:pair",
                 "profile_selection_contract_version": 1,
                 "nodes": [{"id": "plan-b", "model_profile": "balanced-deep",
                            "profile_demand": None, "profile_selection": selection}]}
        path = Path(self.tmp.name) / "pair-route.json"
        path.write_text(json.dumps(route))
        args = argparse.Namespace(
            route_file=str(path), route_node="plan-b",
            resolved_model_settings={"profile": "balanced"},
            pair_model_context={"status": "rotated", "sealed_profile": "balanced-deep",
                                "profile": "balanced", "sibling_model": "fixture-model"},
        )
        receipt = PROFILE.selection_receipt(args)
        self.assertEqual(receipt["profile_selection_source"], "explicit")
        self.assertEqual(receipt["model_diversity"], "rotated")
        self.assertEqual(receipt["model_source"], "profile+diversity")


class RepeatEscalationTest(unittest.TestCase):
    """D1 seam 3: the same failure settling twice moves a producing stage one profile up per repeat,
    an environment repeat to a harness without an OS sandbox, and past either to the owner."""

    ROUTE = {"route_id": "rt-x", "nodes": [
        {"id": "execute", "kind": "pipeline-stage", "unit": "dev/backend", "model_profile": "balanced"},
        {"id": "impl-review", "kind": "review-worker", "unit": "qa/code-review", "model_profile": "light",
         "depends_on": ["execute"]},
        {"id": "plan", "kind": "pipeline-stage", "unit": "plan/plan-author", "model_profile": "top"}]}

    def decide(self, node_id, streak, cls="other"):
        repeat = {"streak": streak, "class": cls, "signature": ("FAIL", cls, ()),
                  "attempts": [f"att-{n}" for n in range(streak)]}
        with mock.patch("worker_bootstrap.repeat_failure", return_value=repeat if streak else None):
            return PROFILE.repeat_escalation(self.ROUTE, node_id, "/tmp/jobs.log")

    def test_each_repeat_moves_one_profile_up_and_then_to_the_owner(self):
        self.assertIsNone(self.decide("execute", 0))
        self.assertIsNone(self.decide("execute", 1))
        self.assertEqual({k: v for k, v in self.decide("execute", 2).items()
                          if k in {"kind", "from", "to", "launch_profile"}},
                         {"kind": "profile", "from": "balanced", "to": "balanced-deep",
                          "launch_profile": "balanced-deep"})
        self.assertEqual(self.decide("execute", 3)["to"], "deep")
        past = self.decide("execute", 4)
        # A surface that cannot hand the stage over still runs at the top of the ladder.
        self.assertEqual((past["kind"], past["launch_profile"]), ("owner-inline", "deep"))
        self.assertEqual(self.decide("execute", 2, "judge")["to"], "balanced-deep")

    def test_an_environment_repeat_moves_the_place_not_the_model(self):
        self.assertEqual(self.decide("execute", 2, "environment")["kind"], "place")
        self.assertEqual(self.decide("execute", 2, "host-resource")["kind"], "place")
        self.assertEqual(self.decide("execute", 3, "environment")["kind"], "owner-inline")
        self.assertEqual(self.decide("execute", 3, "environment")["launch_profile"], "balanced")

    def test_a_scope_or_input_repeat_goes_to_the_owner(self):
        for cls in ("scope", "input"):
            self.assertEqual(self.decide("execute", 2, cls)["kind"], "owner-inline")

    def test_judging_stages_and_profiles_outside_the_order_do_not_move(self):
        self.assertIsNone(self.decide("impl-review", 3))
        self.assertIsNone(self.decide("plan", 3))
        self.assertIsNone(PROFILE.repeat_escalation(self.ROUTE, "missing", "/tmp/jobs.log"))
        framed = {"route_id": "rt-x", "nodes": [{"id": "frame", "kind": "map-worker", "unit": "plan/frame",
                                                 "worker_type": "frame", "model_profile": "balanced"}]}
        repeat = {"streak": 2, "class": "input", "signature": ("own", "input", ()), "attempts": ["a", "b"]}
        with mock.patch("worker_bootstrap.repeat_failure", return_value=repeat):
            self.assertIsNone(PROFILE.repeat_escalation(framed, "frame", "/tmp/jobs.log"))
        grouped = {"route_id": "rt-x", "nodes": [{**self.ROUTE["nodes"][0], "parallel_group": "execute"}]}
        repeat = {"streak": 3, "class": "other", "signature": ("FAIL", "other", ()), "attempts": ["a", "b", "c"]}
        with mock.patch("worker_bootstrap.repeat_failure", return_value=repeat):
            self.assertIsNone(PROFILE.repeat_escalation(grouped, "execute", "/tmp/jobs.log"))

    def test_only_the_derived_target_is_verified(self):
        repeat = {"streak": 2, "class": "other", "signature": ("FAIL", "other", ()), "attempts": ["a", "b"]}
        with mock.patch("worker_bootstrap.repeat_failure", return_value=repeat):
            verified = lambda profile: PROFILE.escalated_profile_verified(
                self.ROUTE, "execute", "/tmp/jobs.log", sealed="balanced", profile=profile)
            self.assertTrue(verified("balanced-deep"))
            self.assertFalse(verified("deep"))
            self.assertFalse(verified("balanced"))
        past = {"streak": 4, "class": "other", "signature": ("own", "other", ()), "attempts": list("abcd")}
        with mock.patch("worker_bootstrap.repeat_failure", return_value=past):
            self.assertTrue(PROFILE.escalated_profile_verified(
                self.ROUTE, "execute", "/tmp/jobs.log", sealed="balanced", profile="deep"))
        with mock.patch("worker_bootstrap.repeat_failure", side_effect=OSError("unreadable")):
            self.assertFalse(PROFILE.escalated_profile_verified(
                self.ROUTE, "execute", "/tmp/jobs.log", sealed="balanced", profile="balanced-deep"))

    def test_the_selection_receipt_admits_the_escalated_launch_and_names_its_seal(self):
        selection = PROFILE.resolve_profile_demand(None, explicit_profile="balanced")
        route = {"route_id": "rt-x", "route_hash": "sha256:x", "profile_selection_contract_version": 1,
                 "nodes": [{"id": "execute", "kind": "pipeline-stage", "unit": "dev/backend",
                            "model_profile": "balanced", "profile_demand": None,
                            "profile_selection": selection}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "route.json"
            path.write_text(json.dumps(route))
            args = argparse.Namespace(route_file=str(path), route_node="execute", jobs=str(Path(tmp) / "jobs.log"),
                                      resolved_model_settings={"profile": "balanced-deep"})
            repeat = {"streak": 2, "class": "test-failure", "signature": ("FAIL", "test-failure", ()),
                      "attempts": ["a", "b"]}
            with mock.patch("worker_bootstrap.repeat_failure", return_value=repeat):
                receipt = PROFILE.selection_receipt(args)
            self.assertEqual(receipt["profile_escalated_from"], "balanced")
            self.assertEqual(receipt["profile_selection_digest"], PROFILE._digest(selection))
            with mock.patch("worker_bootstrap.repeat_failure", return_value=None), \
                    self.assertRaises(PROFILE.ModelProfileError) as refused:
                PROFILE.selection_receipt(argparse.Namespace(**{**vars(args), "profile_escalated_from": None}))
            self.assertEqual(refused.exception.reason, "profile-selection-mismatch")


class ReviewModelChoiceTest(unittest.TestCase):
    """Independent review needs another model, not another harness: usage orders the harnesses,
    and a review whose head would judge with its producer's model changes the model first."""

    CONFIGS = {adapter: PROFILE.load_config(ROOT / "adapters" / adapter / "config" / "models.conf")
               for adapter in ("claude", "codex", "opencode")}

    def model(self, adapter, profile):
        return PROFILE.resolve_profile_values(adapter, self.CONFIGS[adapter], profile)["model"]

    def choose(self, order, profile, producers, **kwargs):
        return PROFILE.review_model_choice(order, profile, producers,
                                           config_for=lambda adapter: self.CONFIGS[adapter], **kwargs)

    def test_a_distinct_model_keeps_the_usage_first_harness(self):
        choice = self.choose(["codex", "claude"], "balanced-deep", [self.model("claude", "balanced")])
        self.assertEqual((choice["harness"], choice["status"], choice["profile"]), ("codex", "distinct", None))

    def test_the_same_model_turns_to_another_model_of_the_same_harness(self):
        producer = self.model("claude", "balanced-deep")
        choice = self.choose(["claude", "codex"], "balanced-deep", [producer])
        self.assertEqual((choice["harness"], choice["status"]), ("claude", "rotated"))
        self.assertNotEqual(choice["model"], producer)
        self.assertIn(choice["profile"], ("balanced", "light"))

    def test_without_another_model_the_next_harness_takes_it(self):
        # Codex balanced and light share one model in the shipped config: a codex light review of a
        # codex balanced producer has no other codex model below it.
        producer = self.model("codex", "balanced")
        self.assertEqual(self.model("codex", "light"), producer)
        choice = self.choose(["codex", "claude"], "light", [producer])
        self.assertEqual((choice["harness"], choice["status"], choice["profile"]), ("claude", "moved", None))
        self.assertNotEqual(choice["model"], producer)

    def test_with_no_other_model_anywhere_it_runs_the_same_model_and_says_so(self):
        producer = self.model("codex", "balanced")
        for order, movable in ((["codex"], None), (["codex", "claude"], lambda name: False)):
            with self.subTest(order=order):
                choice = self.choose(order, "light", [producer], movable=movable)
                self.assertEqual((choice["harness"], choice["status"], choice["model"]),
                                 ("codex", "same-model", producer))

    def test_a_rotation_out_of_usage_moves_on(self):
        producer = self.model("claude", "balanced-deep")
        choice = self.choose(["claude", "codex"], "balanced-deep", [producer],
                             rotation_limited=lambda adapter, candidate: adapter == "claude")
        self.assertEqual((choice["harness"], choice["status"]), ("codex", "moved"))

    def test_nothing_is_compared_without_a_producer_model_or_for_a_selected_top(self):
        self.assertIsNone(self.choose(["claude"], "balanced-deep", []))
        self.assertIsNone(self.choose(["claude"], "top", [self.model("claude", "deep")]))
        self.assertIsNone(self.choose([], "deep", ["opus"]))

    def test_the_rotation_also_avoids_every_producer_model(self):
        config = dict(self.CONFIGS["claude"])
        sonnet = self.model("claude", "balanced")
        result = PROFILE.pair_model_rotation("claude", config, "deep", self.model("claude", "deep"),
                                             avoid_models=[sonnet])
        self.assertIsNotNone(result)
        self.assertNotIn(result["model"], (sonnet, self.model("claude", "deep")))

    def test_one_model_under_two_provider_routes_is_the_same_model(self):
        # OpenCode serves one model under `opencode` and `opencode-go` (its catalog gives both the
        # same family, release and limits); a bare name is that model too.
        self.assertTrue(PROFILE.same_model("opencode/muse-ember-1.1-free", ["opencode-go/muse-ember-1.1-free"]))
        self.assertTrue(PROFILE.same_model("openai/gpt-6.2-sol", ["gpt-6.2-sol"]))
        self.assertFalse(PROFILE.same_model("opencode-go/muse-spark-1.3-contributor", ["opencode-go/muse-ember-1.1-free"]))
        self.assertFalse(PROFILE.same_model("", [""]))
        choice = PROFILE.review_model_choice(
            ["opencode"], "light", ["opencode/" + PROFILE.model_identity(self.model("opencode", "light"))],
            config_for=lambda adapter: self.CONFIGS[adapter])
        self.assertNotEqual(choice["status"], "distinct")

    def plan(self, legs):
        return PROFILE.review_rotation_plan(legs, config_for=lambda adapter: self.CONFIGS[adapter])

    def test_a_selected_top_leg_keeps_its_tier_in_the_plan(self):
        top = self.model("claude", "top")
        for legs in ([{"id": "r", "harness": "claude", "profile": "top", "index": 0, "producers": [top]}],
                     [{"id": "r", "harness": "claude", "profile": "top", "index": 0, "producers": [top]},
                      {"id": "a", "harness": "codex", "profile": "light", "index": 1, "producers": [top]}]):
            with self.subTest(width=len(legs)):
                entry = self.plan(legs)["r"]
                self.assertEqual((entry["status"], entry["candidate"]), ("same-model-selected", None))
        self.assertIsNone(self.choose(["claude"], "top", [top]))

    def test_a_turn_goes_one_model_down_at_most(self):
        # Two Claude `deep` legs on the producer's opus: one turns to sonnet, the one model a step
        # down; the other keeps opus and says so -- no review falls to haiku.
        opus, sonnet = self.model("claude", "deep"), self.model("claude", "balanced")
        for second in ("deep", "balanced-deep"):
            with self.subTest(second=second):
                legs = [{"id": "r", "harness": "claude", "profile": "deep", "index": 0, "producers": [opus]},
                        {"id": "a", "harness": "claude", "profile": second, "index": 1, "producers": [opus]}]
                plan = self.plan(legs)
                self.assertEqual((plan["a"]["status"], plan["a"]["candidate"]["model"]), ("pair", sonnet))
                self.assertEqual((plan["r"]["status"], plan["r"]["candidate"]), ("same-model", None))
                # the same plan from the other order: every reader agrees
                self.assertEqual(self.plan(list(reversed(legs))), plan)
        self.assertIsNone(PROFILE.pair_model_rotation("claude", self.CONFIGS["claude"], "deep", opus,
                                                      avoid_models=[sonnet], one_step=True))
        self.assertIsNotNone(PROFILE.pair_model_rotation("claude", self.CONFIGS["claude"], "deep", opus,
                                                         avoid_models=[sonnet]))

    def test_the_record_follows_the_model_that_runs(self):
        record = PROFILE.review_same_model_record
        base = {"producer_models": ["opus"], "sealed_profile": "deep"}
        self.assertEqual(record({**base, "status": "rotated"}, "sonnet"), None)
        self.assertEqual(record({**base, "status": "same-model", "searched": True}, "opus"),
                         {"model_diversity": "same-model", "model_diversity_from": "deep/opus"})
        for pair, expected in (({"status": "target-limited", "searched": True}, "same-model"),
                               ({"status": "same-model-selected", "selected": True}, "same-model-selected"),
                               ({"status": "explicit-model", "selected": True}, "same-model-selected"),
                               ({"status": "explicit-model", "selected": False}, "same-model-unchecked"),
                               ({"status": "unverified-kept-sealed"}, "same-model-unchecked")):
            with self.subTest(pair=pair):
                self.assertEqual(record({**base, **pair}, "opus")["model_diversity"], expected)
        # a same-model status the actual model does not bear out is not kept
        self.assertEqual(record({**base, "status": "same-model"}, "sonnet")["model_diversity"], "distinct")
        self.assertIsNone(record({"status": "same-model"}, "opus"))
        self.assertIsNone(record(None, "opus"))

    def test_a_pair_without_a_producer_keeps_the_sibling_rule(self):
        legs = [{"id": "p", "harness": "claude", "profile": "deep", "index": 0, "producers": []},
                {"id": "q", "harness": "claude", "profile": "balanced-deep", "index": 1, "producers": []}]
        plan = self.plan(legs)
        expected = PROFILE.pair_model_rotation("claude", self.CONFIGS["claude"], "balanced-deep",
                                               self.model("claude", "deep"))
        self.assertEqual((plan["q"]["status"], plan["q"]["candidate"]), ("pair", expected))
        self.assertEqual(plan["p"]["status"], "distinct")

    def test_the_producer_is_the_predecessor_or_the_one_shot_owner(self):
        team = {"route_id": "rt-team", "nodes": [
            {"id": "execute", "kind": "pipeline-stage"},
            {"id": "impl-review", "kind": "review-worker", "depends_on": ["execute"]},
            {"id": "closure", "kind": "review-worker", "depends_on": ["impl-review"]}]}
        solo = {"route_id": "rt-solo", "nodes": [
            {"id": "impl-review", "kind": "review-worker", "depends_on": []},
            {"id": "one-shot", "kind": "capability-owner", "worker_type": "owner",
             "depends_on": ["impl-review"]}]}
        unit = {"route_id": "rt-unit", "nodes": [{"id": "review", "kind": "review-worker"}]}
        self.assertEqual(PROFILE.review_producer_nodes(team, team["nodes"][1]), ["execute"])
        self.assertEqual(PROFILE.review_producer_nodes(team, team["nodes"][2]), [])
        self.assertEqual(PROFILE.review_producer_nodes(team, team["nodes"][0]), [])
        self.assertEqual(PROFILE.review_producer_nodes(solo, solo["nodes"][0]), ["one-shot"])
        self.assertEqual(PROFILE.review_producer_nodes(unit, unit["nodes"][0]), [])

    def test_the_producer_model_is_its_latest_registered_run(self):
        route = {"route_id": "rt-team", "route_hash": "sha256:team", "nodes": [
            {"id": "execute", "kind": "pipeline-stage"},
            {"id": "impl-review", "kind": "review-worker", "depends_on": ["execute"]}]}
        row = ("2026-12-16T00:00:0{n}Z\t{status}\t/w\t/w\tslug-{n}\troute_id=rt-team,route_node=execute,"
               "attempt_id=att-{n},launch_started=1,harness=codex,model={model}\n")
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text(row.format(n=1, status="done", model="gpt-6.1-sol")
                            + row.format(n=2, status="done", model="gpt-6-luna"), encoding="utf-8")
            self.assertEqual(PROFILE.review_producer_models(route, route["nodes"][1], jobs), ["gpt-6-luna"])
            self.assertEqual(PROFILE.review_producer_models(route, route["nodes"][0], jobs), [])
            self.assertEqual(PROFILE.review_producer_models(route, route["nodes"][1], Path(tmp) / "absent"), [])

    def test_a_separately_started_code_review_finds_its_maker_in_the_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            main, one, longer, two = (Path(tmp) / name for name in ("repo", "repo-wt/one", "repo-wt/one-2", "repo-wt/two"))
            for folder in (one, longer, two):
                folder.mkdir(parents=True)
                (folder / ".git").write_text("gitdir: elsewhere\n")
            (main / ".git").mkdir(parents=True)
            jobs = Path(tmp) / "jobs.log"

            def row(n, folder, model, status="done", **extra):
                meta = {"worker_type": "owner", "attempt_id": f"att-{n}", "launch_started": "1", "model": model, **extra}
                return (f"2026-12-29T00:00:0{n}Z\t{status}\t{folder}\t{folder}\tslug-{n}\t"
                        + ",".join(f"{key}={value}" for key, value in meta.items()) + "\n")

            jobs.write_text(
                row(1, one, "sonnet") + row(2, one, "opus", "running")
                + row(3, one, "haiku", worker_type="review")            # a review made nothing
                + row(4, one, "haiku", launch_started="0", launch_claimed="0", launch_outcome="never-launched")
                + row(5, longer, "gpt-6.2-sol") + row(6, main, "fable"), encoding="utf-8")

            def maker(cwd, text="", *, unit="qa/code-review", capability="unit", registry=jobs):
                node = {"id": "unit", "kind": "map-worker", "worker_type": "review", "unit": unit}
                return PROFILE.review_producer_models({"route_id": "rt-u", "capability": capability, "cwd": str(cwd),
                                                       "work_request": {"text": text}, "nodes": [node]}, node, registry)

            # Started in the worktree: the owner that worked there last, whatever the task text names.
            self.assertEqual(maker(one, f"see {longer}"), ["opus"])
            self.assertEqual(maker(two), [])                             # no owner row for this folder
            # Started in the repository's own folder: exactly one worktree with an owner row, by its whole path.
            for text in (f"review {one}", f"`{one}/utilities/a.py`", f"{one}에서 만든 것, 저장소는 {main}", f"{one}."):
                with self.subTest(text=text):
                    self.assertEqual(maker(main, text), ["opus"])
            self.assertEqual(maker(main, f"review {longer}"), ["gpt-6.2-sol"])     # not the shorter name inside it
            self.assertEqual(maker(main, f"review {one} and {two}"), ["opus"])     # `two` has no owner row
            for text in (f"review {one} and {longer}", f"review {main}", f"/mnt{one}", "review PR #3099", ""):
                with self.subTest(text=text):
                    self.assertEqual(maker(main, text), [])
            # Another unit, another route and an unreadable registry leave the comparison out.
            self.assertEqual(maker(one, unit="qa/root-cause"), [])
            self.assertEqual(maker(one, capability="audit"), [])
            self.assertEqual(maker(one, registry=Path(tmp) / "absent"), [])


class FrameTierLadder(unittest.TestCase):
    def test_the_ladder_maps_every_owner_profile_to_its_frame_pair(self):
        expected = {
            "top": {"anchor": "top", "others": "top"},
            "deep": {"anchor": "top", "others": "top"},
            "balanced-deep": {"anchor": "top", "others": "top"},
            "balanced": {"anchor": "top", "others": "top"},
            "light": {"anchor": "top", "others": "top"},
        }
        for owner, rungs in expected.items():
            with self.subTest(owner=owner):
                self.assertEqual(PROFILE.frame_profile_for_owner(owner), rungs)

    def test_every_portable_owner_profile_has_a_rung(self):
        # A missing rung would silently fall back to `light` for a real owner
        # profile, which is the quiet-wrong-answer failure the table exists to
        # prevent.
        for profile in PROFILE.PORTABLE_PROFILES:
            if profile == "mini":
                continue  # `mini` is never an owner profile
            with self.subTest(profile=profile):
                self.assertIn(profile, PROFILE.FRAME_PROFILE_LADDER)

    def test_an_unknown_or_absent_owner_profile_frames_conservatively(self):
        for value in (None, "", "not-a-profile"):
            with self.subTest(value=value):
                self.assertEqual(PROFILE.frame_profile_for_owner(value),
                                 PROFILE.FRAME_PROFILE_LADDER["light"])
                self.assertEqual(PROFILE.frame_profile_for_owner(value), {"anchor": "top", "others": "top"})

    def test_the_returned_mapping_cannot_mutate_the_table(self):
        rungs = PROFILE.frame_profile_for_owner("deep")
        rungs["anchor"] = "mini"
        self.assertEqual(PROFILE.FRAME_PROFILE_LADDER["deep"]["anchor"], "top")

    def test_frame_is_a_top_worker_type_and_the_anchor_demand_is_valid(self):
        self.assertEqual(PROFILE.TOP_WORKER_TYPES, frozenset({"owner", "frame"}))
        # A registered depth-1 frame worker may carry `top`; a depth-2 frame
        # worker still may not (the depth-2 door is the stage/review class).
        PROFILE.validate_registered_profile(
            "top", registered_worker=True, dispatch_depth=1, worker_type="frame")
        with self.assertRaises(PROFILE.ModelProfileError) as deep_frame:
            PROFILE.validate_registered_profile(
                "top", registered_worker=True, dispatch_depth=2, worker_type="frame")
        self.assertEqual(deep_frame.exception.reason, "profile-top-depth-forbidden")
        # The shape demand must actually resolve `top`, or the compiler's
        # anchor sealing would fail at every standard+ compile.
        selection = PROFILE.resolve_profile_demand(
            PROFILE.FRAME_ANCHOR_SHAPE_DEMAND, explicit_profile="top")
        self.assertEqual(selection["resolved_profile"], "top")
        self.assertEqual(selection["reason"], "explicit-top-exception")


class PriorFrameProfilePolicyTest(unittest.TestCase):
    """The one prior frame policy (v2.167.1-v2.169.0) a verifier still accepts for a sealed route.

    The literals below are the values read from `git show v2.169.0:utilities/model_profile.py`; they
    are spelled out here on purpose, so a later edit of the production table cannot move them."""

    LADDER = {
        "top": {"anchor": "top", "others": "deep"},
        "deep": {"anchor": "top", "others": "deep"},
        "balanced-deep": {"anchor": "deep", "others": "deep"},
        "balanced": {"anchor": "balanced-deep", "others": "balanced-deep"},
        "light": {"anchor": "balanced", "others": "balanced"},
    }
    EXECUTION_REASON = ("one direction brief, written once, with no multi-step execution of "
                        "its own")

    def test_the_prior_ladder_is_the_one_released_before_the_top_top_default(self):
        for owner, rungs in self.LADDER.items():
            with self.subTest(owner=owner):
                self.assertEqual(PROFILE.frame_profile_for_owner(owner, prior=True), rungs)

    def test_the_default_policy_is_unchanged_and_differs_from_the_prior_one(self):
        for owner in self.LADDER:
            with self.subTest(owner=owner):
                self.assertEqual(PROFILE.frame_profile_for_owner(owner),
                                 {"anchor": "top", "others": "top"})
        self.assertNotEqual(PROFILE.frame_profile_for_owner("deep"),
                            PROFILE.frame_profile_for_owner("deep", prior=True))

    def test_an_unknown_or_absent_owner_profile_takes_the_prior_light_rung(self):
        for value in (None, "", "not-a-profile"):
            with self.subTest(value=value):
                self.assertEqual(PROFILE.frame_profile_for_owner(value, prior=True),
                                 self.LADDER["light"])

    def test_the_returned_prior_mapping_cannot_mutate_the_table(self):
        rungs = PROFILE.frame_profile_for_owner("deep", prior=True)
        rungs["others"] = "mini"
        self.assertEqual(PROFILE.PRIOR_FRAME_PROFILE_LADDER["deep"]["others"], "deep")

    def test_the_prior_intrinsic_demand_differs_only_in_the_execution_reason(self):
        prior = PROFILE.frame_anchor_shape_demand(prior=True)
        current = PROFILE.frame_anchor_shape_demand()
        self.assertEqual(current, PROFILE.FRAME_ANCHOR_SHAPE_DEMAND)
        self.assertEqual(prior["execution_reason"], self.EXECUTION_REASON)
        self.assertNotEqual(prior["execution_reason"], current["execution_reason"])
        self.assertEqual({k: v for k, v in prior.items() if k != "execution_reason"},
                         {k: v for k, v in current.items() if k != "execution_reason"})
        prior["evidence_refs"].append("x")
        self.assertEqual(PROFILE.frame_anchor_shape_demand(prior=True)["evidence_refs"],
                         ["roles/units/plan/frame.md"])

    def test_the_prior_demand_resolves_top_and_hashes_differently(self):
        prior = PROFILE.frame_anchor_shape_demand(prior=True)
        selection = PROFILE.resolve_profile_demand(prior, explicit_profile="top")
        self.assertEqual(selection["resolved_profile"], "top")
        self.assertNotEqual(
            PROFILE.normalize_profile_demand(prior),
            PROFILE.normalize_profile_demand(PROFILE.FRAME_ANCHOR_SHAPE_DEMAND))


if __name__ == "__main__":
    unittest.main()
