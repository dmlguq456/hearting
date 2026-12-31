#!/usr/bin/env python3
"""V2 model-limit projection tests using the native API response contract."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import opencode_context_window as context


def model_info(*, context_limit=900000, input_limit=600000, output_limit=32000,
               enabled=True, status="active", model_id="catalog-name",
               provider="fixture", transport_id="provider-model", variants=None):
    limits = {"context": context_limit, "output": output_limit}
    if input_limit is not ...:
        limits["input"] = input_limit
    row = {
        "id": model_id,
        "modelID": transport_id,
        "providerID": provider,
        "name": "Fixture model",
        "status": status,
        "enabled": enabled,
        "limit": limits,
    }
    if variants is not None:
        row["variants"] = variants
    return row


class OpenCodeV2ContextTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="opencode-v2-context-")
        self.addCleanup(self.temp.cleanup)
        self.cwd = Path(self.temp.name)
        self.location = {"directory": str(self.cwd)}

    def model_response(self, *rows):
        return {"location": self.location, "data": list(rows)}

    def default_response(self, row):
        return {"location": self.location, "data": row}

    def test_v2_uses_exact_catalog_key_native_provider_and_reobserves_cap(self):
        selected = model_info(context_limit=900000, input_limit=700000,
                              output_limit=32000, model_id="friendly", transport_id="real-api-id")
        applied = model_info(context_limit=650000, input_limit=500000,
                             output_limit=18000, model_id="friendly", transport_id="real-api-id")
        config = {
            "model": "fixture/friendly#quality",
            "provider": {"fixture": {"models": {"friendly": {"limit": {
                "context": 650000, "input": 500000, "output": 18000,
            }}}}},
            "providers": {"fixture": {"settings": {"baseURL": "http://provider.invalid"},
                "models": {"friendly": {"modelID": "real-api-id", "limit": {
                    "context": 850000, "input": 650000, "output": 24000,
                }, "variants": {"quality": {"reasoningEffort": "high"}}}}}},
            "plugin": ["retained-plugin"],
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        }
        responses = [self.model_response(selected), self.model_response(applied)]
        with mock.patch.object(context, "_installed_version",
                               side_effect=AssertionError("launch version was re-probed")), \
                mock.patch.object(context, "_api_json", side_effect=responses) as api:
            launch = context.prepare_launch_context(
                model="fixture/friendly#quality", variant="quality",
                context_window="800000", config_content=json.dumps(config),
                cwd=str(self.cwd), environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"},
                command="opencode-fixture",
            )

        self.assertEqual([call.args[0] for call in api.call_args_list], [
            "/api/model", "/api/model",
        ])
        self.assertEqual(launch["model"], "fixture/friendly#quality")
        self.assertEqual(launch["variant"], "quality")
        self.assertEqual(launch["catalog_limits"], {"context": None, "input": None, "output": None})
        self.assertEqual(launch["configured_limits"], {"context": None, "input": None, "output": None})
        self.assertEqual(launch["native_limits"], {"context": 900000, "input": 700000, "output": 32000})
        self.assertEqual(launch["applied_limits"], {"context": 650000, "input": 500000, "output": 18000})
        self.assertEqual(launch["final_limits"], launch["applied_limits"])
        self.assertEqual(launch["native_application"],
                         "standalone-api:OPENCODE_CONFIG_CONTENT:providers-model-limit")
        self.assertEqual(launch["execution_mode"], "standalone")
        self.assertEqual(launch["runtime_target"], "standalone-per-command")
        self.assertIsNone(launch["server_identity"])
        self.assertEqual(launch["location_identity"], str(self.cwd))
        self.assertEqual(launch["config_identity"], hashlib.sha256(
            launch["config_content"].encode("utf-8")).hexdigest())
        result_config = json.loads(launch["config_content"])
        self.assertEqual(result_config["provider"], config["provider"])
        self.assertEqual(result_config["providers"]["fixture"]["models"]["friendly"]["limit"], {
            "context": 650000, "input": 500000, "output": 18000,
        })
        self.assertEqual(result_config["providers"]["fixture"]["models"]["friendly"]["modelID"],
                         "real-api-id")
        self.assertEqual(result_config["plugin"], config["plugin"])
        self.assertEqual(result_config["permissions"], config["permissions"])
        self.assertEqual(launch["compaction_policy"]["state"], "unknown")
        self.assertEqual(launch["compaction_policy"]["reason"],
                         "native-v2-compaction-behavior-unverified")

    def test_v2_inherit_reads_default_and_allows_only_limit_changes(self):
        before = model_info(context_limit=900000, input_limit=500000,
                            model_id="default", transport_id="default-api-id")
        after = model_info(context_limit=750000, input_limit=500000,
                           model_id="default", transport_id="default-api-id")
        config = {"model": "fixture/default", "providers": {"fixture": {
            "models": {"default": {"limit": {"context": 900000, "input": 500000,
                                                    "output": 32000}}}}}}
        responses = [self.default_response(before), self.default_response(after)]
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=responses):
            launch = context.prepare_launch_context(
                model="inherit", context_window="750000", config_content=json.dumps(config),
                cwd=str(self.cwd), environ={}, command="opencode-fixture",
            )
        self.assertEqual(launch["model"], "fixture/default")
        self.assertEqual(launch["final_limits"]["context"], 750000)

    def test_v2_requires_exact_enabled_model_and_valid_limits(self):
        cases = [
            (self.model_response(), "missing or ambiguous"),
            (self.model_response(model_info(), model_info()), "missing or ambiguous"),
            (self.model_response(model_info(enabled=False)), "disabled or malformed"),
            (self.model_response(model_info(status="unknown")), "disabled or malformed"),
            (self.model_response(model_info(context_limit=True)), "limit.context"),
            (self.model_response(model_info(input_limit=-1)), "limit.input"),
            (self.model_response(model_info(output_limit=None)), "limit.output"),
        ]
        for payload, expected in cases:
            with self.subTest(expected=expected), self.assertRaisesRegex(
                    context.OpenCodeContextError, expected):
                context._v2_model_info(payload, cwd=str(self.cwd), model="fixture/catalog-name")
        optional_input = context._v2_model_info(
            self.model_response(model_info(input_limit=...)), cwd=str(self.cwd),
            model="fixture/catalog-name",
        )
        self.assertIsNone(optional_input["limits"]["input"])

    def test_v2_retries_one_initial_snapshot_before_plugin_settlement(self):
        before = model_info(context_limit=900000, input_limit=..., output_limit=8192)
        after = model_info(context_limit=800000, input_limit=..., output_limit=8192)
        config = {"providers": {"fixture": {"models": {"catalog-name": {
            "limit": {"context": 900000, "output": 8192}}}}}}
        responses = [self.model_response(), self.model_response(before),
                     self.model_response(after)]
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=responses) as api:
            launch = context.prepare_launch_context(
                model="fixture/catalog-name#quality", context_window="800000",
                config_content=json.dumps(config), cwd=str(self.cwd), environ={},
                command="opencode-fixture",
            )
        self.assertEqual(api.call_count, 3)
        self.assertEqual(launch["variant"], "quality")
        self.assertEqual(launch["applied_limits"], {
            "context": 800000, "input": None, "output": 8192,
        })

    def test_the_cap_the_last_launch_foretold_is_checked_beside_the_first_question(self):
        before = model_info(context_limit=900000, input_limit=..., output_limit=8192)
        after = model_info(context_limit=800000, input_limit=..., output_limit=8192)
        for limits, asked in (({"context": 800000, "input": None, "output": 8192}, 2),    # foretold
                              ({"context": 500000, "input": None, "output": 8192}, 3),    # another cap: asked again
                              (None, 2)):                                                 # nothing to go by
            together, calls = threading.Barrier(2), []

            def answer(_path, *, env, **_options):
                capped = json.loads(env["OPENCODE_CONFIG_CONTENT"]).get("providers")
                calls.append(capped)
                if limits is not None and len(calls) <= 2:
                    together.wait(timeout=20)   # passes only when both are asked at once
                return self.model_response(after if capped else before)

            with self.subTest(limits=limits), \
                    mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                    mock.patch.object(context, "_api_json", side_effect=answer):
                launch = context.prepare_launch_context(
                    model="fixture/catalog-name", context_window="800000", config_content="{}",
                    cwd=str(self.cwd), environ={}, command="opencode-fixture", likely_limits=limits)
                self.assertEqual(len(calls), asked)
                self.assertEqual(launch["applied_limits"], {"context": 800000, "input": None, "output": 8192})
                self.assertEqual(launch["final_limits"]["context"], 800000)

    def test_a_wrong_guess_whose_server_may_still_run_starts_no_other(self):
        before = model_info(context_limit=900000, input_limit=..., output_limit=8192)
        for cleared, starts in ((False, 2), (True, 4)):   # gone: its own retry, then the real question
            calls, lock = [], threading.Lock()

            def answer(_path, *, env, **_options):
                capped = json.loads(env["OPENCODE_CONFIG_CONTENT"]).get("providers")
                with lock:
                    calls.append(capped)
                if capped and capped["fixture"]["models"]["catalog-name"]["limit"]["context"] == 500000:
                    raise context.OpenCodeInspectionUnavailable("stalled", timeout_like=True, probe_cleared=cleared)
                return self.model_response(model_info(context_limit=800000, input_limit=..., output_limit=8192)
                                           if capped else before)

            with self.subTest(cleared=cleared), \
                    mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                    mock.patch.object(context, "_api_json", side_effect=answer):
                launch = lambda: context.prepare_launch_context(  # noqa: E731
                    model="fixture/catalog-name", context_window="800000", config_content="{}", cwd=str(self.cwd),
                    environ={}, command="opencode-fixture",
                    likely_limits={"context": 500000, "input": None, "output": 8192})
                if cleared:
                    self.assertEqual(launch()["applied_limits"]["context"], 800000)
                else:
                    with self.assertRaises(context.OpenCodeInspectionUnavailable):
                        launch()
                self.assertEqual(len(calls), starts)

    def test_the_last_launch_s_limits_are_read_for_the_same_model_and_window_only(self):
        def row(model, window, limit, extra=""):
            return ("t\tdone\tr\tw\ts\t" + f"opencode_context_window_native_model={model},opencode_context_window_request={window},"
                    f"opencode_context_window_applied_limit_context={limit},opencode_context_window_applied_limit_input=absent,"
                    f"opencode_context_window_applied_limit_output=9{extra}")
        rows = [row("p/m", "100", "70"), row("p/m", "100", "80"), row("p/m", "200", "90"), row("p/m2", "100", "60"),
                "t\tdone\tr\tw\ts\tnote=opencode_context_window_native_model=p/m"]
        self.assertEqual(context.last_applied_limits(rows, "p/m", "100"), {"context": 80, "input": None, "output": 9})
        self.assertEqual(context.last_applied_limits(rows + [row("p/m", "100", "broken")], "p/m", 100)["context"], 80)
        self.assertIsNone(context.last_applied_limits(rows, "p/other", "100"))
        self.assertIsNone(context.last_applied_limits([], "p/m", "100"))

    def test_v2_fits_an_observed_unsupported_variant_instead_of_refusing(self):
        variants = [{"id": "low", "settings": {}}, {"id": "medium"}, {"id": "high"}]
        before = model_info(model_id="gemini-4-argon", transport_id="argon", variants=variants)
        after = model_info(model_id="gemini-4-argon", transport_id="argon",
                           context_limit=800000, variants=variants)
        config = {"providers": {"fixture": {"models": {"gemini-4-argon": {
            "limit": {"context": 900000, "output": 32000}}}}}}
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=[
                    self.model_response(before), self.model_response(after)]):
            launch = context.prepare_launch_context(
                model="fixture/gemini-4-argon", variant="xhigh",
                context_window="800000", config_content=json.dumps(config),
                cwd=str(self.cwd), environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"},
                command="opencode-fixture")
        self.assertEqual(launch["variant"], "high")
        self.assertEqual(launch["variant_fit_from"], "xhigh")
        self.assertEqual(launch["catalog_fit_observer"], "launch-snapshot")

    def test_v2_fits_downward_ladder_gaps_and_keeps_a_supported_request_unkeyed(self):
        config = {"providers": {"fixture": {"models": {"gemini-4-argon": {
            "limit": {"context": 900000, "output": 32000}}}}}}
        for observed, requested, expected, fit_from in (
                ([{"id": "low"}, {"id": "high"}, {"id": "max"}], "xhigh", "high", "xhigh"),
                ([{"id": "high"}, {"id": "max"}], "low", "high", "low"),
                ([{"id": "low"}, {"id": "high"}], "high", "high", None),
                ([{"id": "custom"}], "xhigh", "xhigh", None),
                ([{"id": "low"}, {"id": "high"}], "none", "none", None)):
            before = model_info(model_id="gemini-4-argon", transport_id="argon", variants=observed)
            after = model_info(model_id="gemini-4-argon", transport_id="argon",
                               context_limit=800000, variants=observed)
            with self.subTest(requested=requested, observed=[row["id"] for row in observed]), \
                    mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                    mock.patch.object(context, "_api_json", side_effect=[
                        self.model_response(before), self.model_response(after)]):
                launch = context.prepare_launch_context(
                    model="fixture/gemini-4-argon", variant=requested,
                    context_window="800000", config_content=json.dumps(config),
                    cwd=str(self.cwd), environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"},
                    command="opencode-fixture")
            self.assertEqual(launch["variant"], expected)
            self.assertEqual(launch.get("variant_fit_from"), fit_from)
            self.assertEqual("catalog_fit_observer" in launch, fit_from is not None)

    def test_v2_observed_supported_variants_launch_and_unobserved_rows_stay_unchanged(self):
        variants = [{"id": "low"}, {"id": "medium"}, {"id": "high"}]
        before = model_info(model_id="gemini-4-argon", transport_id="argon", variants=variants)
        after = model_info(model_id="gemini-4-argon", transport_id="argon",
                           context_limit=800000, variants=variants)
        config = {"providers": {"fixture": {"models": {"gemini-4-argon": {
            "limit": {"context": 900000, "output": 32000}}}}}}
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=[
                    self.model_response(before), self.model_response(after)]):
            launch = context.prepare_launch_context(
                model="fixture/gemini-4-argon#high", variant="high",
                context_window="800000", config_content=json.dumps(config),
                cwd=str(self.cwd), environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"},
                command="opencode-fixture")
        self.assertEqual(launch["variant"], "high")
        self.assertEqual(launch["final_limits"]["context"], 800000)

        glm_variants = [{"id": "low"}, {"id": "high"}, {"id": "max"}]
        glm_before = model_info(model_id="glm-5.3-flash", transport_id="glm",
                                variants=glm_variants)
        glm_after = model_info(model_id="glm-5.3-flash", transport_id="glm",
                               context_limit=800000, variants=glm_variants)
        glm_config = {"providers": {"fixture": {"models": {"glm-5.3-flash": {
            "limit": {"context": 900000, "output": 32000}}}}}}
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=[
                    self.model_response(glm_before), self.model_response(glm_after)]):
            launch = context.prepare_launch_context(
                model="fixture/glm-5.3-flash#max", variant="max",
                context_window="800000", config_content=json.dumps(glm_config),
                cwd=str(self.cwd), environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"},
                command="opencode-fixture")
        self.assertEqual(launch["variant"], "max")

        plain_before = model_info(model_id="plain", transport_id="plain")
        plain_after = model_info(model_id="plain", transport_id="plain", context_limit=800000)
        plain_config = {"providers": {"fixture": {"models": {"plain": {
            "limit": {"context": 900000, "output": 32000}}}}}}
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=[
                    self.model_response(plain_before), self.model_response(plain_after)]):
            launch = context.prepare_launch_context(
                model="fixture/plain#xhigh", variant="xhigh",
                context_window="800000", config_content=json.dumps(plain_config),
                cwd=str(self.cwd), environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"},
                command="opencode-fixture")
        self.assertEqual(launch["variant"], "xhigh")

    def test_v2_rejects_wrong_location(self):
        wrong_location = {"location": {"directory": str(self.cwd.parent)},
                          "data": [model_info()]}
        with self.assertRaisesRegex(context.OpenCodeContextError, "differs from launch directory"):
            context._v2_model_info(wrong_location, cwd=str(self.cwd), model="fixture/catalog-name")

    def test_current_v2_catalog_resolves_without_reading_a_retained_models_dev_cache(self):
        row = model_info(model_id="current-name", transport_id="upstream/current", input_limit=...)
        after = model_info(model_id="current-name", transport_id="upstream/current",
                           context_limit=800000, input_limit=...)
        config = {"providers": {"fixture": {"models": {"current-name": {
            "modelID": "upstream/current", "limit": {"context": 900000, "output": 32000}}}}}}
        with mock.patch.object(context, "_native_limits", side_effect=AssertionError("stale v1 cache read")), \
                mock.patch.object(context, "_api_json", side_effect=[self.model_response(row),
                                                                     self.model_response(after)]):
            launch = context.prepare_launch_context(
                model="fixture/current-name", context_window="800000",
                config_content=json.dumps(config), cwd=str(self.cwd),
                environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"}, command="opencode-fixture")
        self.assertEqual(launch["model"], "fixture/current-name")
        self.assertEqual(launch["final_limits"]["context"], 800000)
        with self.assertRaisesRegex(context.OpenCodeContextError, "missing or ambiguous"):
            context._v2_model_info(self.model_response(row), cwd=str(self.cwd),
                                   model="fixture/retired-name")

    def test_reused_shared_server_ignoring_client_environment_fails_closed(self):
        row = model_info(context_limit=900000)
        unchanged = model_info(context_limit=900000)
        config = {"providers": {"fixture": {"models": {"catalog-name": {
            "limit": {"context": 900000, "output": 32000}}}}}}
        responses = [self.model_response(row), self.model_response(unchanged)]
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=responses) as api:
            with self.assertRaisesRegex(context.OpenCodeContextError, "exceeds applied cap"):
                context.prepare_launch_context(
                    model="fixture/catalog-name", context_window="800000",
                    config_content=json.dumps(config), cwd=str(self.cwd), environ={},
                    command="opencode-fixture",
                )
        self.assertEqual(api.call_count, 2)
        before_env = api.call_args_list[0].kwargs["env"]
        after_env = api.call_args_list[1].kwargs["env"]
        self.assertNotEqual(before_env["OPENCODE_CONFIG_CONTENT"],
                            after_env["OPENCODE_CONFIG_CONTENT"])

    def test_api_probe_uses_the_supported_standalone_native_target(self):
        with mock.patch.object(context, "_run", return_value='{"location":{},"data":[]}') as run:
            context._api_json("/api/model", cwd=str(self.cwd), env={}, command="opencode-fixture")
        self.assertEqual(run.call_args.args[0], [
            "opencode-fixture", "api", "--standalone", "GET", "/api/model",
        ])

    def test_v2_rejects_a_final_api_limit_above_the_applied_cap(self):
        before = model_info(context_limit=900000, input_limit=600000, output_limit=16000)
        unchanged = model_info(context_limit=900000, input_limit=600000, output_limit=16000)
        config = {"providers": {"fixture": {"models": {"catalog-name": {
            "limit": {"context": 900000, "input": 600000, "output": 16000}}}}}}
        responses = [self.model_response(before), self.model_response(unchanged)]
        with mock.patch.object(context, "_installed_version", return_value="2.0.32"), \
                mock.patch.object(context, "_api_json", side_effect=responses):
            with self.assertRaisesRegex(context.OpenCodeContextError, "exceeds applied cap"):
                context.prepare_launch_context(
                    model="fixture/catalog-name", context_window="800000",
                    config_content=json.dumps(config), cwd=str(self.cwd), environ={},
                    command="opencode-fixture",
                )

    # -- a runtime that gives no answer is not a model without a limit (2026-12-01) -------------------
    def fake_opencode(self, *, version="exec sleep 5", api="exec sleep 5", debug="echo '{}'"):
        """An `opencode` stand-in that records each call and answers by subcommand."""
        calls = self.cwd / "calls"
        executable = self.cwd / "opencode-fixture"
        executable.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{calls}"\n'
            'case "$1" in\n'
            f"  --version) {version} ;;\n"
            f"  api) {api} ;;\n"
            f"  debug) {debug} ;;\n"
            "esac\n", encoding="utf-8")
        executable.chmod(0o755)
        return str(executable), calls

    def prepare(self, executable, environ):
        return context.prepare_launch_context(
            model="fixture/catalog-name", context_window="800000", config_content="{}",
            cwd=str(self.cwd), environ=environ, command=executable)

    def test_a_model_api_that_does_not_answer_in_time_is_an_unavailable_runtime(self):
        executable, calls = self.fake_opencode()
        with mock.patch.object(context, "INSPECTION_TIMEOUT_SECONDS", 0.3):
            with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "timed out") as raised:
                self.prepare(executable, {"OPENCODE_RUNTIME_VERSION": "2.0.32"})
        # A stall is asked once more (the failed group is already reaped);
        # the second stall settles it.
        self.assertEqual(calls.read_text().splitlines(), [
            "api --standalone GET /api/model", "api --standalone GET /api/model"])
        self.assertEqual(raised.exception.stage, "before")
        self.assertTrue(raised.exception.timeout_like)

    def test_a_model_api_that_fails_is_an_unavailable_runtime_and_a_missing_model_is_not(self):
        executable, calls = self.fake_opencode(api="exit 3")
        with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "exited 3") as raised:
            self.prepare(executable, {"OPENCODE_RUNTIME_VERSION": "2.0.32"})
        # A non-zero exit is a settled answer: no retry, and not a stall.
        self.assertEqual(calls.read_text().splitlines(), ["api --standalone GET /api/model"])
        self.assertEqual(raised.exception.stage, "before")
        self.assertFalse(raised.exception.timeout_like)
        answer = json.dumps({"location": self.location, "data": [model_info(model_id="other")]})
        executable, _calls = self.fake_opencode(api=f"echo '{answer}'")
        with self.assertRaisesRegex(context.OpenCodeContextError, "missing or ambiguous") as raised:
            self.prepare(executable, {"OPENCODE_RUNTIME_VERSION": "2.0.32"})
        self.assertNotIsInstance(raised.exception, context.OpenCodeInspectionUnavailable)

    def test_an_unread_version_does_not_take_the_v1_path(self):
        executable, calls = self.fake_opencode()
        with mock.patch.object(context, "VERSION_TIMEOUT_SECONDS", 0.3):
            with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "did not report its version") as raised:
                self.prepare(executable, {})
        self.assertEqual(calls.read_text().splitlines(), ["--version"])   # no `debug config`
        self.assertEqual(raised.exception.stage, "version")

    def test_version_probe_uses_shared_parser_for_v_prefixed_output(self):
        class FakeProcess:
            pid = 424242
            returncode = 0

            def communicate(self, timeout=None):
                return "opencode v2.0.32\n", ""

            def poll(self):
                return 0

        with mock.patch.object(context.subprocess, "Popen", return_value=FakeProcess()) as popen:
            self.assertEqual(context._installed_version(
                "opencode-fixture", cwd=str(self.cwd), env={}), "2.0.32")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


    # -- the probe owns its process group and retakes a stalled snapshot -------------------

    def _process_dead(self, pid: int, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            except OSError:
                return True
            if stat.rsplit(")", 1)[-1].split()[0] == "Z":
                return True
            time.sleep(0.05)
        return False

    def test_a_timed_out_inspection_reaps_its_whole_group_including_the_grandchild(self):
        client_pid = self.cwd / "client.pid"
        grandchild_pid = self.cwd / "grandchild.pid"
        executable = self.cwd / "opencode-fixture"
        executable.write_text(
            "#!/bin/sh\n"
            f'echo "$$" > "{client_pid}"\n'
            f'sleep 30 &\n'
            f'echo "$!" > "{grandchild_pid}"\n'
            "wait\n", encoding="utf-8")
        executable.chmod(0o755)
        with mock.patch.object(context, "INSPECTION_TIMEOUT_SECONDS", 0.3), \
                mock.patch.object(context, "_GROUP_TERMINATE_GRACE_SECONDS", 0.5):
            with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "timed out"):
                context._run([str(executable), "api", "--standalone", "GET", "/api/model"],
                             cwd=str(self.cwd), env={})
        pids = [int(client_pid.read_text().strip()), int(grandchild_pid.read_text().strip())]
        dead = [self._process_dead(pid) for pid in pids]
        for pid, gone in zip(pids, dead):
            if not gone:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        self.assertEqual(dead, [True, True],
                         f"client and grandchild must both be reaped, pids={pids}")

    def _setsid_term_ignoring_client(self, grandchild_pid: Path) -> Path:
        """Fake client whose grandchild mimics the real serve shape: own
        session (setsid), ignores SIGTERM, inherits the client env."""
        grandchild = self.cwd / "grandchild.py"
        grandchild.write_text(
            "import os, signal, time\n"
            "from pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f'Path("{grandchild_pid}").write_text(str(os.getpid()))\n'
            "time.sleep(30)\n", encoding="utf-8")
        executable = self.cwd / "opencode-fixture"
        executable.write_text(
            "#!/bin/sh\n"
            f'setsid python3 "{grandchild}" &\n'
            "wait\n", encoding="utf-8")
        executable.chmod(0o755)
        return executable

    def _kill_quietly(self, pid: int):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    def test_a_timed_out_inspection_reaps_a_setsid_grandchild_that_ignores_term(self):
        grandchild_pid = self.cwd / "grandchild.pid"
        executable = self._setsid_term_ignoring_client(grandchild_pid)
        with mock.patch.object(context, "INSPECTION_TIMEOUT_SECONDS", 0.3), \
                mock.patch.object(context, "_GROUP_TERMINATE_GRACE_SECONDS", 0.5):
            with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "timed out"):
                context._run([str(executable), "api", "--standalone", "GET", "/api/model"],
                             cwd=str(self.cwd), env={})
        pid = int(grandchild_pid.read_text().strip())
        gone = self._process_dead(pid)
        if not gone:
            self._kill_quietly(pid)
        self.assertTrue(gone, f"setsid TERM-ignoring grandchild {pid} must be reaped")

    def test_marker_reap_leaves_other_markers_and_other_windows_untouched(self):
        # A bystander carrying a different probe marker, and one carrying no
        # marker at all (another window's server shape), both in their own
        # sessions: neither may be signaled by this probe's reap.
        marker_env = context._PROBE_MARKER_ENV
        other_env = {**os.environ, marker_env: "hearting-inspection-other-window"}
        plain_env = {key: value for key, value in os.environ.items() if key != marker_env}
        bystanders = [
            subprocess.Popen(["sleep", "30"], env=other_env, start_new_session=True),
            subprocess.Popen(["sleep", "30"], env=plain_env, start_new_session=True),
        ]
        grandchild_pid = self.cwd / "grandchild.pid"
        executable = self._setsid_term_ignoring_client(grandchild_pid)
        try:
            with mock.patch.object(context, "INSPECTION_TIMEOUT_SECONDS", 0.3), \
                    mock.patch.object(context, "_GROUP_TERMINATE_GRACE_SECONDS", 0.5):
                with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "timed out"):
                    context._run([str(executable), "api", "--standalone", "GET", "/api/model"],
                                 cwd=str(self.cwd), env={})
            own_pid = int(grandchild_pid.read_text().strip())
            own_gone = self._process_dead(own_pid)
            if not own_gone:
                self._kill_quietly(own_pid)
            self.assertTrue(own_gone, f"own marker grandchild {own_pid} must be reaped")
            for bystander in bystanders:
                self.assertFalse(
                    self._process_dead(bystander.pid, timeout=0.2),
                    f"bystander {bystander.pid} must survive another probe's reap")
        finally:
            for bystander in bystanders:
                self._kill_quietly(bystander.pid)
                try:
                    bystander.wait(timeout=3)
                except subprocess.SubprocessError:
                    pass

    def test_probe_marker_is_in_the_client_env_only_and_fresh_each_run(self):
        code = ("import os, sys; "
                f"print(os.environ.get('{context._PROBE_MARKER_ENV}', ''))")
        env: dict[str, str] = {}
        markers = []
        for _ in range(2):
            output = context._run([sys.executable, "-c", code],
                                  cwd=str(self.cwd), env=env)
            markers.append(output.strip())
        # The client (and therefore its serve child) inherits a marker, each
        # run gets a different one, and the caller's env dict is untouched.
        self.assertTrue(all(markers))
        self.assertEqual(len(set(markers)), 2)
        self.assertEqual(env, {})
        self.assertNotIn(context._PROBE_MARKER_ENV, os.environ)

    def test_a_timeout_is_not_retried_while_the_failed_probes_marker_survives(self):
        stalled = context.OpenCodeInspectionUnavailable(
            "timed out", timeout_like=True, probe_marker="hearting-inspection-x",
            probe_cleared=False)
        recovered = self.model_response(model_info())
        with mock.patch.object(context, "_api_json",
                               side_effect=[stalled, recovered]) as api:
            with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "timed out"):
                context._v2_snapshot(cwd=str(self.cwd), env={}, command="opencode-fixture",
                                     model="fixture/catalog-name")
        self.assertEqual(api.call_count, 1)

    def test_a_stalled_snapshot_that_recovers_is_retried_once_and_launches(self):
        before = self.model_response(model_info(context_limit=900000, input_limit=500000,
                                                output_limit=16000))
        after = self.model_response(model_info(context_limit=800000, input_limit=500000,
                                               output_limit=16000))
        before_file = self.cwd / "before.json"
        after_file = self.cwd / "after.json"
        before_file.write_text(json.dumps(before), encoding="utf-8")
        after_file.write_text(json.dumps(after), encoding="utf-8")
        calls = self.cwd / "calls"
        counter = self.cwd / "count"
        executable = self.cwd / "opencode-fixture"
        executable.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{calls}"\n'
            f'n=$(cat "{counter}" 2>/dev/null || echo 0)\n'
            "n=$((n + 1))\n"
            f'echo "$n" > "{counter}"\n'
            'case "$1" in\n'
            "  api)\n"
            '    if [ "$n" -eq 1 ]; then exec sleep 5; fi\n'
            f'    if [ "$n" -eq 2 ]; then cat "{before_file}"; else cat "{after_file}"; fi\n'
            "    ;;\n"
            "esac\n", encoding="utf-8")
        executable.chmod(0o755)
        config = {"providers": {"fixture": {"models": {"catalog-name": {
            "limit": {"context": 900000, "input": 500000, "output": 16000}}}}}}
        with mock.patch.object(context, "INSPECTION_TIMEOUT_SECONDS", 0.3), \
                mock.patch.object(context, "_GROUP_TERMINATE_GRACE_SECONDS", 0.5):
            launch = context.prepare_launch_context(
                model="fixture/catalog-name", context_window="800000",
                config_content=json.dumps(config), cwd=str(self.cwd),
                environ={"OPENCODE_RUNTIME_VERSION": "2.0.32"}, command=str(executable))
        self.assertEqual(launch["final_limits"]["context"], 800000)
        self.assertEqual(calls.read_text().splitlines(), [
            "api --standalone GET /api/model",
            "api --standalone GET /api/model",
            "api --standalone GET /api/model",
        ])

    def test_timeout_retry_budget_is_one_per_snapshot_across_the_settlement_reread(self):
        # timeout -> retry payload is an unsettled (empty) snapshot ->
        # settlement re-read stalls again. The per-snapshot budget is spent,
        # so the third call settles it: exactly 3 calls, never a 4th.
        empty = {"location": self.location, "data": []}
        empty_file = self.cwd / "empty.json"
        empty_file.write_text(json.dumps(empty), encoding="utf-8")
        calls = self.cwd / "calls"
        counter = self.cwd / "count"
        executable = self.cwd / "opencode-fixture"
        executable.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{calls}"\n'
            f'n=$(cat "{counter}" 2>/dev/null || echo 0)\n'
            "n=$((n + 1))\n"
            f'echo "$n" > "{counter}"\n'
            'case "$1" in\n'
            "  api)\n"
            '    if [ "$n" -eq 2 ]; then\n'
            f'      cat "{empty_file}"\n'
            "    else\n"
            "      exec sleep 5\n"
            "    fi\n"
            "    ;;\n"
            "esac\n", encoding="utf-8")
        executable.chmod(0o755)
        with mock.patch.object(context, "INSPECTION_TIMEOUT_SECONDS", 0.3), \
                mock.patch.object(context, "_GROUP_TERMINATE_GRACE_SECONDS", 0.5):
            with self.assertRaisesRegex(context.OpenCodeInspectionUnavailable, "timed out") as raised:
                self.prepare(str(executable), {"OPENCODE_RUNTIME_VERSION": "2.0.32"})
        self.assertEqual(calls.read_text().splitlines(), [
            "api --standalone GET /api/model",
            "api --standalone GET /api/model",
            "api --standalone GET /api/model",
        ])
        self.assertTrue(raised.exception.timeout_like)


if __name__ == "__main__":
    unittest.main()
