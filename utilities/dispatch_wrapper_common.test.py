#!/usr/bin/env python3
"""The helpers the three dispatch wrappers shared letter for letter now live once (audit §4 #10)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import argparse
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import fcntl
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from shutil import copy2 as shutil_copy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402
import dispatch_wrapper_common as C  # noqa: E402
import dispatch_resource_wait as WAIT  # noqa: E402
from dispatch_contract import resolve_agent_home  # noqa: E402
from split_module_fixture import patch_split, split_patch  # noqa: E402
import opencode_enabled_fixture  # noqa: E402

_fixture_spec = importlib.util.spec_from_file_location(
    "wrapper_resource_workflow_fixture", ROOT / "utilities" / "workflow_supervisor.test.py")
FIX = importlib.util.module_from_spec(_fixture_spec)
sys.modules[_fixture_spec.name] = FIX
_fixture_spec.loader.exec_module(FIX)

ALIASES = {
    "fail": "fail", "jobs_lock": "jobs_lock", "process_start_ticks": "process_start_ticks",
    "read_launch_fence_failure": "read_launch_fence_failure", "resolve_artifact_root": "resolve_artifact_root",
    "_is_report_bundle_publish_stage": "is_report_bundle_publish_stage",
    "resolve_report_bundle_root": "resolve_report_bundle_root", "seed_launch_heartbeat": "seed_launch_heartbeat",
    "_route_node_leg_fields": "route_node_leg_fields", "_supervisor_route": "supervisor_route",
    "prepare_review_output_request": "prepare_review_output_request",
    "watch_early_death": "watch_early_death",
    "write_reset_cache": "write_reset_cache",
    "diff_attribution_prompt": "diff_attribution_prompt",
}


def load(harness: str):
    spec = importlib.util.spec_from_file_location(
        f"{harness}_dispatch_headless_common", ROOT / "adapters" / harness / "bin" / "dispatch-headless.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EarlyWatchWindowTest(unittest.TestCase):
    """SD-15: the early watch ends once the attempt log shows the model answering."""

    ANSWERS = {
        "claude": {"type": "assistant", "message": {"role": "assistant", "model": "claude-x-1", "content": []}},
        "supervisor": {"type": "dispatch.supervisor.model-response", "parent_attempt_id": "att-x"},
        "codex-message": {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
        "codex-command": {"type": "item.started", "item": {"type": "command_execution", "command": "ls"}},
        "codex-reasoning": {"type": "item.completed", "item": {"type": "reasoning"}},
        "opencode-text": {"type": "text", "sessionID": "ses_1", "part": {"type": "text", "text": "hi"}},
        "opencode-tool": {"type": "tool_use", "sessionID": "ses_1", "part": {"type": "tool"}},
    }
    NOT_ANSWERS = [
        {"type": "system", "subtype": "init", "model": "claude-x-1"},
        {"type": "assistant", "error": "rate_limit", "message": {"role": "assistant", "model": "claude-x-1"}},
        {"type": "assistant", "is_api_error_message": True, "message": {"role": "assistant", "model": "claude-x-1"}},
        {"type": "assistant", "message": {"role": "assistant", "model": "<synthetic>",
                                          "content": [{"type": "text", "text": "You've hit your limit"}]}},
        {"type": "user", "message": {"role": "user", "content": "assistant"}},
        {"type": "dispatch.supervisor.session", "session_id": "s"},
        {"type": "dispatch.supervisor.turn-started"},
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {"type": "userMessage"}},
        {"type": "item.completed", "item": {"type": "error", "message": "warning"}},
        {"type": "step_start", "part": {"type": "step-start"}},
    ]

    def watch(self, events, seconds, code="import time; time.sleep(30)"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        log = Path(temp.name) / "attempt.jsonl"
        log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        if code == "pass":
            proc.wait()
        started = time.monotonic()
        death = C.watch_early_death(proc, log, seconds)
        return death, time.monotonic() - started

    def test_window_ends_when_the_log_shows_the_model_answering(self):
        for name, answer in self.ANSWERS.items():
            with self.subTest(name):
                death, waited = self.watch([{"type": "system", "subtype": "init"}, answer], 6)
                self.assertIsNone(death)
                self.assertLess(waited, 3)

    def test_without_an_answer_the_whole_window_is_watched(self):
        death, waited = self.watch(self.NOT_ANSWERS, 1.2)
        self.assertIsNone(death)
        self.assertGreaterEqual(waited, 1.2)

    def test_an_exited_child_is_judged_whatever_its_log_answered(self):
        events = [self.ANSWERS["claude"]]
        temp_death = "You've hit your session limit · resets 3pm"
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        log = Path(temp.name) / "attempt.jsonl"
        log.write_text("".join(json.dumps(event) + "\n" for event in events) + temp_death + "\n",
                       encoding="utf-8")
        proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
        proc.wait()
        self.assertEqual(C.watch_early_death(proc, log, 6), ("session-limit", "3pm"))


class WrapperCommonTest(unittest.TestCase):
    def test_pair_hint_without_route_evidence_keeps_the_sealed_profile(self):
        args = argparse.Namespace(model_profile="deep", pair_model_profile="balanced",
                                  route_file=None, owner_route_binding=None, model=None)
        context = C.prepare_pair_model_rotation(args, harness="claude")
        self.assertEqual(context["status"], "none")
        self.assertEqual(context["profile"], "deep")
        self.assertEqual(args.model_profile, "deep")

    def _pair_args(self, base, hint="balanced"):
        from model_profile import resolve_profile_demand
        route = {"route_id": "rt-pair", "route_hash": "sha256:pair", "nodes": [
            {"id": "plan-a", "parallel_group": "plan", "model_profile": "deep",
             "profile_demand": None, "profile_selection": resolve_profile_demand(None, explicit_profile="deep")},
            {"id": "plan-b", "parallel_group": "plan", "model_profile": "balanced-deep",
             "profile_demand": None, "profile_selection": resolve_profile_demand(None, explicit_profile="balanced-deep")},
        ]}
        route["profile_selection_contract_version"] = 1
        route_path = Path(base) / "route.json"
        route_path.write_text(json.dumps(route))
        jobs = Path(base) / "jobs.log"
        jobs.write_text("")
        return argparse.Namespace(
            model_profile="balanced-deep", pair_model_profile=hint,
            route_file=str(route_path), owner_route_binding=None, route_node="plan-b",
            action="start", attempt_id="att-current", parent_attempt_id="att-parent",
            fallback_hop="same-harness-headless", fallback_ordinal=1,
            artifact_root=str(base), agent_home=str(ROOT), jobs=str(jobs),
            worker_type="stage", model=None, registered_worker=1, dispatch_depth=2,
            inherit_model_settings=False, model_role="fast implementer", effort=None,
            capacity_retry=0,
        )

    def test_review_pin_model_is_explicit_only_for_review_legs(self):
        with tempfile.TemporaryDirectory() as base:
            args = self._pair_args(base)
            route_path = Path(args.route_file)
            route = json.loads(route_path.read_text())
            route["selection_pins"] = {"contract_version": 1, "review": {
                "harness": "claude", "model": "vendor/review-model", "effort": None}}
            route["nodes"][1]["kind"] = "review-worker"
            route_path.write_text(json.dumps(route))
            context = C.prepare_pair_model_rotation(args, harness="claude")
            self.assertEqual(context["status"], "explicit-model")
            route["nodes"][1]["kind"] = "pipeline-stage"
            route_path.write_text(json.dumps(route))
            args = self._pair_args(base)
            route_path.write_text(json.dumps(route))
            context = C.prepare_pair_model_rotation(args, harness="claude")
            self.assertNotEqual(context["status"], "explicit-model")

    def test_pair_hint_is_rederived_from_batch_reservation_and_shared_models(self):
        manifest = {"members": [
            {"route_node": "plan-a", "model_profile": "deep", "harness": "claude"},
            {"route_node": "plan-b", "model_profile": "balanced-deep", "harness": "claude"},
        ]}
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN": "token-fixture"}), \
             mock.patch("dispatch_contract.replica_batch_expectation", return_value={}), \
             mock.patch("dispatch_contract.resolve_model_governor_root", return_value=Path(td) / "governor"), \
             split_patch("dispatch_contract._governor_json", return_value={
                 "state": "unclaimed", "batch_manifest": manifest}), \
             mock.patch("route_authority.require_batch_reservation"), \
             mock.patch("replica_batch_contract.verify_manifest", return_value=(manifest, "digest", {})), \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "ok"}):
            args = self._pair_args(td)
            context = C.prepare_pair_model_rotation(args, harness="claude")
            wrapper = load("claude")
            settings = wrapper.resolve_model_settings(args)
            args.resolved_model_settings = settings
            from model_profile import selection_receipt
            receipt = selection_receipt(args)
        self.assertEqual(context["status"], "rotated", context)
        self.assertEqual(context["profile"], "balanced")
        self.assertEqual(args.model_profile, "balanced-deep")
        self.assertEqual(settings["profile"], "balanced")
        self.assertNotEqual(settings["model"], context["sibling_model"])
        self.assertEqual(receipt["model_diversity"], "rotated")
        self.assertEqual(receipt["model_source"], "profile+diversity")

    def test_cross_harness_manifest_keeps_the_sealed_profile_despite_pair_hint(self):
        manifest = {"members": [
            {"route_node": "plan-a", "model_profile": "deep", "harness": "codex"},
            {"route_node": "plan-b", "model_profile": "balanced-deep", "harness": "claude"},
        ]}
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN": "token-fixture"}), \
             mock.patch("dispatch_contract.replica_batch_expectation", return_value={}), \
             mock.patch("dispatch_contract.resolve_model_governor_root", return_value=Path(td) / "governor"), \
             split_patch("dispatch_contract._governor_json", return_value={
                 "state": "unclaimed", "batch_manifest": manifest}), \
             mock.patch("route_authority.require_batch_reservation"), \
             mock.patch("replica_batch_contract.verify_manifest", return_value=(manifest, "digest", {})):
            args = self._pair_args(td)
            context = C.prepare_pair_model_rotation(args, harness="claude")
            wrapper = load("claude")
            settings = wrapper.resolve_model_settings(args)
        self.assertEqual(context["status"], "unverified-kept-sealed")
        self.assertEqual(context["profile"], "balanced-deep")
        self.assertEqual(settings["profile"], "balanced-deep")
        self.assertEqual(args.model_profile, "balanced-deep")

    def test_unmatched_pair_hint_keeps_the_sealed_profile(self):
        manifest = {"members": [
            {"route_node": "plan-a", "model_profile": "deep", "harness": "claude"},
            {"route_node": "plan-b", "model_profile": "balanced-deep", "harness": "claude"},
        ]}
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN": "token-fixture"}), \
             mock.patch("dispatch_contract.replica_batch_expectation", return_value={}), \
             mock.patch("dispatch_contract.resolve_model_governor_root", return_value=Path(td) / "governor"), \
             split_patch("dispatch_contract._governor_json", return_value={
                 "state": "unclaimed", "batch_manifest": manifest}), \
             mock.patch("route_authority.require_batch_reservation"), \
             mock.patch("replica_batch_contract.verify_manifest", return_value=(manifest, "digest", {})), \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "ok"}):
            args = self._pair_args(td, hint="light")
            context = C.prepare_pair_model_rotation(args, harness="claude")
        self.assertEqual(context["status"], "unverified-kept-sealed")
        self.assertEqual(context["profile"], "balanced-deep")
        self.assertEqual(args.model_profile, "balanced-deep")

    def _review_args(self, base, *, producer_model, hint):
        from model_profile import resolve_profile_demand
        route = {"route_id": "rt-review", "route_hash": "sha256:review", "profile_selection_contract_version": 1,
                 "nodes": [
                     {"id": "execute", "kind": "pipeline-stage", "model_profile": "balanced"},
                     {"id": "impl-review", "kind": "review-worker", "depends_on": ["execute"],
                      "model_profile": "balanced-deep", "profile_demand": None,
                      "profile_selection": resolve_profile_demand(None, explicit_profile="balanced-deep")}]}
        route_path = Path(base) / "route.json"
        route_path.write_text(json.dumps(route))
        jobs = Path(base) / "jobs.log"
        jobs.write_text("now\tdone\t/repo\t/tree\texecute\t"
                        f"route_id={route['route_id']},route_hash={route['route_hash']},route_node=execute,"
                        f"harness=claude,model={producer_model},attempt_id=att-execute,launch_started=1\n")
        return argparse.Namespace(
            model_profile="balanced-deep", pair_model_profile=hint, route_file=str(route_path),
            owner_route_binding=None, route_node="impl-review", worker_type="review", action="start",
            artifact_root=str(base), agent_home=str(ROOT), jobs=str(jobs), model=None, registered_worker=1,
            dispatch_depth=2, inherit_model_settings=False, model_role="fast implementer", effort=None,
            reasoning=None, variant=None, capacity_retry=0)

    def test_a_review_leg_on_its_producers_model_is_rederived_from_the_registry(self):
        # Independent review needs another model: the launcher re-derives the turn the selector asked
        # for from the producer's registered model; a review on another model runs as sealed.
        from model_config import resolve_config
        from model_profile import resolve_profile_values, selection_receipt
        config, _ = resolve_config("claude", source_root=ROOT)
        same = resolve_profile_values("claude", config, "balanced-deep")["model"]
        other = resolve_profile_values("claude", config, "balanced")["model"]
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "ok"}):
            args = self._review_args(td, producer_model=same, hint="balanced")
            context = C.prepare_pair_model_rotation(args, harness="claude")
            settings = load("claude").resolve_model_settings(args)
            args.resolved_model_settings = settings
            receipt = selection_receipt(args)
            self.assertEqual((context["status"], context["profile"]), ("rotated", "balanced"))
            self.assertEqual((settings["profile"], args.model_profile), ("balanced", "balanced-deep"))
            self.assertEqual(receipt["model_diversity"], "rotated")
            self.assertEqual(receipt["model_diversity_from"], f"balanced-deep/{same}")
            self.assertNotIn("model_hint", receipt)
            # A hint is only compared with the launcher's own plan: a different one is noted, not followed.
            args = self._review_args(td, producer_model=same, hint="light")
            context = C.prepare_pair_model_rotation(args, harness="claude")
            self.assertEqual((context["status"], context["profile"]), ("rotated", "balanced"))
            self.assertEqual(context["detail"], "hint-differs-from-plan:light")
            self.assertTrue(context["hint_differs"])
            settings = load("claude").resolve_model_settings(args)
            args.resolved_model_settings = settings
            receipt = selection_receipt(args)
            self.assertEqual(receipt["model_hint"], "differs")
            self.assertEqual(receipt["model_diversity"], "rotated")
            # The legacy (unversioned) receipt carries the same fixed token.
            route = json.loads(Path(args.route_file).read_text())
            route.pop("profile_selection_contract_version", None)
            Path(args.route_file).write_text(json.dumps(route))
            legacy = selection_receipt(args)
            self.assertEqual(legacy["model_hint"], "differs")
            # Without the selector's hint (a later fallback hop, a direct start) the leg takes the
            # same turn itself; with that model out of usage it runs its own and says so.
            args = self._review_args(td, producer_model=same, hint=None)
            context = C.prepare_pair_model_rotation(args, harness="claude")
            self.assertEqual((context["status"], context["profile"]), ("rotated", "balanced"))
            with mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "limited(test)"}):
                args = self._review_args(td, producer_model=same, hint=None)
                context = C.prepare_pair_model_rotation(args, harness="claude")
            self.assertEqual((context["status"], context["profile"]), ("same-model", "balanced-deep"))
            # A usage-state read failure after the hint comparison leaves no
            # hint fact behind: the comparison never completed.
            with mock.patch("dispatch_capacity_evidence.usage_states", side_effect=OSError("unreadable")):
                args = self._review_args(td, producer_model=same, hint="light")
                context = C.prepare_pair_model_rotation(args, harness="claude")
            self.assertEqual(context["status"], "unverified-kept-sealed")
            self.assertNotIn("hint_differs", context)
            args = self._review_args(td, producer_model=other, hint=None)
            self.assertEqual(C.prepare_pair_model_rotation(args, harness="claude")["status"], "distinct")

    def test_a_review_leg_with_nothing_else_to_run_records_the_same_model(self):
        from model_config import resolve_config
        from model_profile import resolve_profile_values, selection_receipt
        config, _ = resolve_config("codex", source_root=ROOT)
        light = resolve_profile_values("codex", config, "light")["model"]
        with tempfile.TemporaryDirectory() as td:
            args = self._review_args(td, producer_model=light, hint=None)
            route = json.loads(Path(args.route_file).read_text())
            route["nodes"][1]["model_profile"] = "light"
            from model_profile import resolve_profile_demand
            route["nodes"][1]["profile_selection"] = resolve_profile_demand(None, explicit_profile="light")
            Path(args.route_file).write_text(json.dumps(route))
            args.model_profile = "light"
            context = C.prepare_pair_model_rotation(args, harness="codex")
            args.resolved_model_settings = load("codex").resolve_model_settings(args)
            receipt = selection_receipt(args)
        self.assertEqual((context["status"], context["profile"]), ("same-model", "light"))
        self.assertEqual(receipt["model_diversity"], "same-model")
        self.assertEqual(receipt["model_diversity_from"], f"light/{light}")

    def _sealed(self, args, profile):
        from model_profile import resolve_profile_demand
        route = json.loads(Path(args.route_file).read_text())
        route["nodes"][1]["model_profile"] = profile
        route["nodes"][1]["profile_selection"] = resolve_profile_demand(None, explicit_profile=profile)
        Path(args.route_file).write_text(json.dumps(route))
        args.model_profile = profile
        return route

    def test_a_person_selected_top_review_keeps_its_tier_on_every_path(self):
        # A `top` review on its producer's top model is not turned, whatever hint arrives (an older
        # selector's, or none), and the record says the person's tier was kept.
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        config, _ = resolve_config("claude", source_root=ROOT)
        top = resolve_profile_values("claude", config, "top")["model"]
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "ok"}):
            for hint in ("deep", None):
                with self.subTest(hint=hint):
                    args = self._review_args(td, producer_model=top, hint=hint)
                    self._sealed(args, "top")
                    context = C.prepare_pair_model_rotation(args, harness="claude")
                    self.assertEqual((context["status"], context["profile"]), ("same-model-selected", "top"))

    def _group_review(self, td, *, producer_model, profiles, harnesses, hint, node, usage="ok", receipt=False):
        """A review pair on a known producer, launched through the batch reservation mocks; with
        ``receipt`` the selection receipt of the launch that follows, else the decision context."""
        from model_profile import resolve_profile_demand
        args = self._review_args(td, producer_model=producer_model, hint=hint)
        route = json.loads(Path(args.route_file).read_text())
        route["nodes"] = [route["nodes"][0]] + [
            {"id": name, "kind": "review-worker", "depends_on": ["execute"], "parallel_group": "impl-review",
             "parallel_leg_index": index, "model_profile": profile, "profile_demand": None,
             "profile_selection": resolve_profile_demand(None, explicit_profile=profile)}
            for index, (name, profile) in enumerate(zip(("impl-review", "impl-review-alternative"), profiles))]
        Path(args.route_file).write_text(json.dumps(route))
        args.route_node = node
        args.model_profile = dict(zip(("impl-review", "impl-review-alternative"), profiles))[node]
        manifest = {"members": [
            {"route_node": name, "model_profile": profile, "harness": harness}
            for name, profile, harness in zip(("impl-review", "impl-review-alternative"), profiles, harnesses)]}
        stack = [mock.patch.dict(os.environ, {"AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN": "token-fixture"}),
                 mock.patch("dispatch_contract.replica_batch_expectation", return_value={}),
                 mock.patch("dispatch_contract.resolve_model_governor_root", return_value=Path(td) / "governor"),
                 split_patch("dispatch_contract._governor_json",
                             return_value={"state": "unclaimed", "batch_manifest": manifest}),
                 mock.patch("route_authority.require_batch_reservation"),
                 mock.patch("replica_batch_contract.verify_manifest", return_value=(manifest, "digest", {})),
                 mock.patch("dispatch_capacity_evidence.usage_states",
                            return_value={harness: usage for harness in harnesses})]
        for patch in stack:
            patch.start()
        try:
            harness = dict(zip(("impl-review", "impl-review-alternative"), harnesses))[node]
            if not receipt:
                return C.prepare_pair_model_rotation(args, harness=harness)
            from model_profile import selection_receipt
            for name in ("reasoning", "variant"):
                setattr(args, name, getattr(args, name, None))
            args.resolved_model_settings = load(harness).resolve_model_settings(args)
            return selection_receipt(args)
        finally:
            for patch in reversed(stack):
                patch.stop()

    def test_review_pair_legs_follow_the_shared_plan(self):
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        config, _ = resolve_config("claude", source_root=ROOT)
        top = resolve_profile_values("claude", config, "top")["model"]
        opus = resolve_profile_values("claude", config, "deep")["model"]
        with tempfile.TemporaryDirectory() as td:
            # a `top` leg with an older batch's hint keeps top
            context = self._group_review(td, producer_model=top, profiles=("top", "light"),
                                         harnesses=("claude", "codex"), hint="deep", node="impl-review")
            self.assertEqual((context["status"], context["profile"]), ("same-model-selected", "top"))
            # both legs on the producer's model: the pair rule turns the lower leg one model down;
            # the other leg's one step is then taken, so it keeps the sealed model and says so --
            # the same with the batch's hint, without it (a resumed or rerun start), or another one.
            for hint in ("balanced", None, "light"):
                with self.subTest(hint=hint):
                    turned = {node: (lambda c: (c["status"], c["profile"]))(self._group_review(
                        td, producer_model=opus, profiles=("deep", "balanced-deep"),
                        harnesses=("claude", "claude"), hint=hint, node=node))
                        for node in ("impl-review", "impl-review-alternative")}
                    self.assertEqual(turned, {"impl-review": ("same-model", "deep"),
                                              "impl-review-alternative": ("rotated", "balanced")})
            # a turn this launcher finds out of usage is left out, and the leg says it searched
            context = self._group_review(td, producer_model=opus, profiles=("deep", "balanced-deep"),
                                         harnesses=("claude", "claude"), hint=None, usage="limited(test)",
                                         node="impl-review-alternative")
            self.assertEqual((context["status"], context["profile"], context["searched"]),
                             ("target-limited", "balanced-deep", True))

    def test_every_review_leg_left_on_its_producers_model_is_recorded(self):
        # The receipt compares the model that runs with the producer's, whatever path led there:
        # a pair clash with nothing to turn to, a turn out of usage, a leg kept by the pair rule.
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        config, _ = resolve_config("claude", source_root=ROOT)
        light = resolve_profile_values("claude", config, "light")["model"]
        opus = resolve_profile_values("claude", config, "deep")["model"]
        with tempfile.TemporaryDirectory() as td:
            for case, kwargs in (
                    ("pair clash, nothing below", dict(producer_model=light, profiles=("light", "light"),
                                                       harnesses=("claude", "claude"), hint=None,
                                                       node="impl-review-alternative")),
                    ("turn out of usage", dict(producer_model=opus, profiles=("deep", "deep"),
                                               harnesses=("claude", "claude"), hint="balanced",
                                               usage="limited(test)", node="impl-review-alternative")),
                    ("kept by the pair rule", dict(producer_model=opus, profiles=("deep", "deep"),
                                                   harnesses=("claude", "claude"), hint=None,
                                                   node="impl-review"))):
                with self.subTest(case=case):
                    receipt = self._group_review(td, receipt=True, **kwargs)
                    self.assertEqual(receipt["model_diversity"], "same-model", receipt)

    def test_an_explicit_model_on_the_producers_model_says_what_was_done(self):
        # A capacity retry's cascade model ran without the launcher's search (neutral words); a
        # person's own --model is their choice; another model leaves no record.
        from model_profile import review_same_model_record
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        config, _ = resolve_config("claude", source_root=ROOT)
        sonnet = resolve_profile_values("claude", config, "balanced")["model"]
        with tempfile.TemporaryDirectory() as td:
            for model, retry, record in ((sonnet, 1, "same-model-unchecked"), (sonnet, 0, "same-model-selected"),
                                         ("another-model", 1, None)):
                with self.subTest(model=model, retry=retry):
                    args = self._review_args(td, producer_model=sonnet, hint=None)
                    args.model, args.capacity_retry = model, retry
                    context = C.prepare_pair_model_rotation(args, harness="claude")
                    self.assertEqual(context["status"], "explicit-model")
                    self.assertEqual((review_same_model_record(context, model) or {}).get("model_diversity"), record)

    def test_a_separately_started_code_review_turns_off_its_makers_model(self):
        # `compose --unit qa/code-review`: the maker is the owner that last worked in the review's worktree.
        # The turn, the person's choices and the record are those of a review inside one work.
        from model_config import resolve_config
        from model_profile import resolve_profile_demand, resolve_profile_values, selection_receipt
        models = {profile: resolve_profile_values("claude", resolve_config("claude", source_root=ROOT)[0], profile)["model"]
                  for profile in ("deep", "balanced")}
        with tempfile.TemporaryDirectory() as td, \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "ok"}):
            worktree = Path(td) / "tree"
            worktree.mkdir()
            (worktree / ".git").write_text("gitdir: elsewhere\n")

            def launch(maker, pin=None, unit="qa/code-review"):
                args = self._review_args(td, producer_model="-", hint=None)
                node = {"id": "unit", "kind": "map-worker", "worker_type": "review", "unit": unit,
                        "dispatch_depth": 1, "model_profile": "deep", "profile_demand": None,
                        "profile_selection": resolve_profile_demand(None, explicit_profile="deep")}
                Path(args.route_file).write_text(json.dumps({
                    "route_id": "rt-unit", "route_hash": "sha256:unit", "capability": "unit", "cwd": str(worktree),
                    "profile_selection_contract_version": 1, "work_request": {"text": "Review it."}, "nodes": [node],
                    **({"selection_pins": {"contract_version": 1, "review": {
                        "harness": "claude", "model": pin, "effort": None}}} if pin else {})}))
                Path(args.jobs).write_text("" if maker is None else
                    f"now\tdone\t{worktree}\t{worktree}\tmaker\tworker_type=owner,harness=claude,model={maker},"
                    "attempt_id=att-maker,launch_started=1\n")
                args.route_node, args.model_profile, args.dispatch_depth = "unit", "deep", 1
                context = C.prepare_pair_model_rotation(args, harness="claude")
                args.resolved_model_settings = load("claude").resolve_model_settings(args)
                receipt = selection_receipt(args)
                return context["status"], args.resolved_model_settings["model"], receipt.get("model_diversity")

            self.assertEqual(launch(models["deep"]), ("rotated", models["balanced"], "rotated"))
            self.assertEqual(launch(models["balanced"]), ("distinct", models["deep"], "distinct"))
            self.assertEqual(launch(None), ("none", models["deep"], None))
            self.assertEqual(launch(models["deep"], unit="qa/root-cause"), ("none", models["deep"], None))
            # A model the person named (the route's review pin) is kept and recorded as their choice.
            self.assertEqual(launch(models["deep"], pin=models["deep"]),
                             ("explicit-model", models["deep"], "same-model-selected"))

    def test_frame_pair_uses_the_first_registry_rows_actual_model(self):
        from model_config import resolve_config
        from model_profile import resolve_profile_demand, resolve_profile_values, selection_receipt
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config, _ = resolve_config("claude", source_root=ROOT)
            top_model = resolve_profile_values("claude", config, "top")["model"]
            route = {"route_id": "rt-frame-pair", "route_hash": "sha256:frame-pair",
                     "profile_selection_contract_version": 1,
                     "nodes": [{"id": name, "worker_type": "frame", "model_profile": "top",
                                "profile_demand": None,
                                "profile_selection": resolve_profile_demand(None, explicit_profile="top")}
                               for name in ("frame", "frame-alternative")]}
            route_path = base / "route.json"
            route_path.write_text(json.dumps(route))
            jobs = base / "jobs.log"
            jobs.write_text("now\trunning\t/repo\t/tree\tframe\t"
                f"route_id={route['route_id']},route_hash={route['route_hash']},route_node=frame,"
                f"worker_type=frame,harness=claude,model={top_model},attempt_id=att-first\n")
            args = argparse.Namespace(
                model_profile="top", pair_model_profile="deep", route_file=str(route_path),
                owner_route_binding=None, route_node="frame-alternative", worker_type="frame",
                action="start", artifact_root=str(base), agent_home=str(ROOT), jobs=str(jobs), model=None,
                registered_worker=1, dispatch_depth=1, inherit_model_settings=False,
                model_role="deep maker", effort=None, variant=None, capacity_retry=0,
            )
            with mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "ok"}):
                context = C.prepare_pair_model_rotation(args, harness="claude")
                wrapper = load("claude")
                settings = wrapper.resolve_model_settings(args)
                args.resolved_model_settings = settings
                receipt = selection_receipt(args)
        self.assertEqual(context["status"], "rotated")
        self.assertEqual(context["profile"], "deep")
        self.assertEqual(context["sibling_model"], top_model)
        self.assertEqual(settings["profile"], "deep")
        self.assertEqual(args.model_profile, "top")
        self.assertEqual(receipt["model_diversity"], "rotated")

    def test_opencode_frame_pair_skips_collapsed_profiles_and_receipts_balanced_rotation(self):
        from model_config import resolve_config
        from model_profile import resolve_profile_demand, resolve_profile_values, selection_receipt
        table = opencode_enabled_fixture.use(self)
        # A rotation needs a lower profile on another model; the shipped `balanced` runs `top`'s here.
        rows, count = re.subn(r"(?m)^CFG_MODEL_PROFILE_BALANCED=.*$",
                              "CFG_MODEL_PROFILE_BALANCED=model/opencode-go/deepseek-v4.1-flash:max",
                              table.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        table.write_text(rows, encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config, _ = resolve_config("opencode", source_root=ROOT)
            top_model = resolve_profile_values("opencode", config, "top")["model"]
            route = {"route_id": "rt-opencode-frame", "route_hash": "sha256:opencode-frame",
                     "profile_selection_contract_version": 1,
                     "nodes": [{"id": name, "worker_type": "frame", "model_profile": "top",
                                "profile_demand": None,
                                "profile_selection": resolve_profile_demand(None, explicit_profile="top")}
                               for name in ("frame", "frame-alternative")]}
            route_path = base / "route.json"
            route_path.write_text(json.dumps(route))
            jobs = base / "jobs.log"
            jobs.write_text("now\trunning\t/repo\t/tree\tframe\t"
                f"route_id={route['route_id']},route_hash={route['route_hash']},route_node=frame,"
                f"worker_type=frame,harness=opencode,model={top_model},attempt_id=att-first\n")
            args = argparse.Namespace(
                model_profile="top", pair_model_profile="balanced", route_file=str(route_path),
                owner_route_binding=None, route_node="frame-alternative", worker_type="frame",
                action="start", artifact_root=str(base), agent_home=str(ROOT), jobs=str(jobs), model=None,
                registered_worker=1, dispatch_depth=1, inherit_model_settings=False,
                model_role="deep maker", effort=None, variant=None, capacity_retry=0,
            )
            with mock.patch("dispatch_capacity_evidence.usage_states", return_value={"opencode": "ok"}):
                context = C.prepare_pair_model_rotation(args, harness="opencode")
                wrapper = load("opencode")
                settings = wrapper.resolve_model_settings(args)
                args.resolved_model_settings = settings
                receipt = selection_receipt(args)
        self.assertEqual(context["status"], "rotated")
        self.assertEqual(context["profile"], "balanced")
        self.assertEqual(args.model_profile, "top")
        self.assertEqual(settings["profile"], "balanced")
        self.assertNotEqual(settings["model"], top_model)
        self.assertEqual(receipt["model_diversity"], "rotated")
        self.assertEqual(receipt["model_source"], "profile+diversity")

    def test_missing_model_alternative_is_unavailable_and_target_limit_keeps_seal(self):
        from model_config import resolve_config
        from model_profile import resolve_profile_values
        config, receipt = resolve_config("claude", source_root=ROOT)
        config = dict(config)
        for profile in ("balanced-deep", "balanced", "light"):
            config["CFG_MODEL_PROFILE_" + profile.upper().replace("-", "_")] = "deep:medium"
        manifest = {"members": [
            {"route_node": "plan-a", "model_profile": "deep", "harness": "claude"},
            {"route_node": "plan-b", "model_profile": "balanced-deep", "harness": "claude"},
        ]}
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN": "token-fixture"}), \
             mock.patch("model_config.resolve_config", return_value=(config, receipt)), \
             mock.patch("dispatch_contract.replica_batch_expectation", return_value={}), \
             mock.patch("dispatch_contract.resolve_model_governor_root", return_value=Path(td) / "governor"), \
             split_patch("dispatch_contract._governor_json", return_value={
                 "state": "unclaimed", "batch_manifest": manifest}), \
             mock.patch("route_authority.require_batch_reservation"), \
             mock.patch("replica_batch_contract.verify_manifest", return_value=(manifest, "digest", {})):
            args = self._pair_args(td, hint=None)
            unavailable = C.prepare_pair_model_rotation(args, harness="claude")
            wrapper = load("claude")
            settings = wrapper.resolve_model_settings(args)
            args.resolved_model_settings = settings
            from model_profile import selection_receipt
            receipt = selection_receipt(args)
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["profile"], "balanced-deep")
        self.assertEqual(settings["profile"], "balanced-deep")
        self.assertEqual(settings["model"], resolve_profile_values("claude", config, "balanced-deep")["model"])
        self.assertEqual(receipt["model_diversity"], "unavailable")
        self.assertEqual(settings["source"], "profile")

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN": "token-fixture"}), \
             mock.patch("dispatch_contract.replica_batch_expectation", return_value={}), \
             mock.patch("dispatch_contract.resolve_model_governor_root", return_value=Path(td) / "governor"), \
             split_patch("dispatch_contract._governor_json", return_value={
                 "state": "unclaimed", "batch_manifest": manifest}), \
             mock.patch("route_authority.require_batch_reservation"), \
             mock.patch("replica_batch_contract.verify_manifest", return_value=(manifest, "digest", {})), \
             mock.patch("dispatch_capacity_evidence.usage_states", return_value={"claude": "limited(target)"}):
            args = self._pair_args(td)
            limited = C.prepare_pair_model_rotation(args, harness="claude")
        self.assertEqual(limited["status"], "target-limited")
        self.assertEqual(limited["profile"], "balanced-deep")

    def test_runtime_root_preparation_is_optional_and_marker_is_private(self):
        # A valid explicit override must be outside native HOME. The worker's
        # inherited TMPDIR may legitimately live under its local state home.
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            base = Path(tmp)
            artifact = base / "project" / ".agent_reports"
            artifact.mkdir(parents=True)
            runtime = base / "dedicated-runtime"
            prepared = C.prepare_runtime_root(str(artifact), {"AGENT_RUNTIME_DIR": str(runtime)})
            self.assertEqual(prepared, str(runtime))
            self.assertEqual((runtime / ".gitignore").read_bytes(), b"*\n")
            self.assertFalse((runtime / "CACHEDIR.TAG").exists())
            conflict = base / "conflict"
            conflict.mkdir()
            (conflict / ".gitignore").write_text("leave alone\n")
            self.assertEqual(C.prepare_runtime_root(str(artifact), {"AGENT_RUNTIME_DIR": str(conflict)}), "")
            self.assertEqual((conflict / ".gitignore").read_text(), "leave alone\n")
            self.assertEqual(C.prepare_runtime_root(str(artifact), {"AGENT_RUNTIME_DIR": "relative"}), "")

    def test_non_git_runtime_preparation_keeps_external_artifact_and_source_roots_unchanged(self):
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "original"
            source.mkdir()
            user_file = source / "user.txt"
            user_file.write_bytes(b"leave this source alone\n")
            artifact = base / "external-artifacts"
            artifact.mkdir()
            home = base / "home"
            before_names = set(os.listdir(source))
            before_hash = hashlib.sha256(user_file.read_bytes()).hexdigest()
            digest = hashlib.sha256(str(artifact.resolve()).encode("utf-8")).hexdigest()
            expected = home / ".local/state/hearting/dispatch/project-runtimes" / digest
            prepared = C.prepare_runtime_root(
                str(artifact), {"HOME": str(home)}, repository_kind="non-git", source_root=str(source))
            self.assertEqual(prepared, str(expected))
            self.assertEqual((expected / ".gitignore").read_bytes(), b"*\n")
            self.assertEqual(set(os.listdir(source)), before_names)
            self.assertEqual(hashlib.sha256(user_file.read_bytes()).hexdigest(), before_hash)

            conflict = expected.parent / ("e" * 64)
            conflict.mkdir(parents=True)
            (conflict / ".gitignore").write_text("preserve\n", encoding="utf-8")
            self.assertEqual(C.prepare_runtime_root(
                str(artifact), {"HOME": str(home), "AGENT_RUNTIME_DIR": str(conflict)},
                repository_kind="non-git", source_root=str(source)), "")
            self.assertEqual((conflict / ".gitignore").read_text(encoding="utf-8"), "preserve\n")
            self.assertEqual(set(os.listdir(source)), before_names)

    def make_release(self, root: Path):
        root.mkdir(parents=True)
        (root / ".hearting-release.json").write_text(
            '{"schema":1,"version":"fixture"}\n', encoding="utf-8"
        )
        for harness in ("claude", "codex", "opencode"):
            target = root / "adapters" / harness / "bin" / "dispatch-headless.py"
            target.parent.mkdir(parents=True)
            source = ROOT / "adapters" / harness / "bin" / "dispatch-headless.py"
            target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

    def test_guard_refusal_keeps_typed_reason_and_bounded_detail(self):
        stderr = '{"status":"blocked","reason":"unsafe-git-operation","detail":"cherry-pick"}\n'
        self.assertEqual(C._route_guard_refusal(stderr),
                         ("unsafe-git-operation", "cherry-pick"))
        self.assertEqual(C._route_guard_refusal('{"reason":{},"detail":"x"}'),
                         ("worker-route-validation-failed", "guard output lacked a typed refusal"))
        self.assertEqual(C._route_guard_refusal('broken'),
                         ("worker-route-validation-failed", "guard output lacked a typed refusal"))
        self.assertEqual(C._route_guard_refusal('{"status":"blocked","reason":"safe","detail":"x\\ny"}'),
                         ("safe", "x y"))

    def test_guard_drift_notes_do_not_hide_the_typed_refusal(self):
        stderr = ('hearting: gate-off route-cwd-mismatch /work/other\n'
                  '{"status":"blocked","reason":"unsafe-git-state","detail":"detached HEAD in /work/other"}\n')
        self.assertEqual(C._route_guard_refusal(stderr),
                         ("unsafe-git-state", "detached HEAD in /work/other"))

    def test_guard_detail_cannot_inject_receipt_fields_or_terminal_controls(self):
        detail = 'cherry-pick\u2028reason=forged\x1b[31m\x00\x85started=1'
        reason, bounded = C._route_guard_refusal(json.dumps(
            dict(status='blocked', reason='unsafe-git-operation', detail=detail)))
        self.assertEqual(reason, 'unsafe-git-operation')
        self.assertEqual(len(bounded.splitlines()), 1)
        self.assertNotIn('\x1b', bounded)
        self.assertNotIn('\x00', bounded)

    def test_guard_parser_rejects_mixed_output_and_non_ascii_reasons(self):
        refusal = dict(status='blocked', reason='unsafe-git-operation', detail='cherry-pick')
        generic = ('worker-route-validation-failed', 'guard output lacked a typed refusal')
        for value in [json.dumps(refusal)+'\nraw log',
                      json.dumps(refusal)+'\n'+json.dumps(refusal),
                      json.dumps({**refusal, 'reason': 'unsaf\u00e9-git-operation'})]:
            with self.subTest(value=value):
                self.assertEqual(C._route_guard_refusal(value), generic)

    def test_guard_parser_checks_exit_and_existing_identity_without_new_inputs(self):
        refusal = dict(status='blocked', reason='future-refusal', detail='future detail',
                       route_id='rt-other')
        generic = ('worker-route-validation-failed', 'guard output lacked a typed refusal')
        self.assertEqual(C._route_guard_refusal(json.dumps(refusal), returncode=1), generic)
        self.assertEqual(C._route_guard_refusal(json.dumps(refusal), route_id='rt-current'), generic)
        refusal['route_id'] = 'unknown'
        self.assertEqual(C._route_guard_refusal(json.dumps(refusal), route_id='rt-current'),
                         ('future-refusal', 'future detail'))

    def test_route_validation_receipt_uses_guard_reason(self):
        from unittest import mock
        import subprocess
        with tempfile.TemporaryDirectory() as temp:
            route = Path(temp) / 'route.json'
            route.write_text(json.dumps({'schema_version': 2}))
            args = argparse.Namespace(route_id='rt-fixture', route_hash='sha256:fixture',
                route_node='execute', registry_digest='fixture', write_scope='source/**',
                route_file=str(route), worktree=temp, artifact_root=temp,
                capability='autopilot-code', intensity='standard', unit='dev/backend',
                action='start', model_role='fast implementer', model_profile='balanced',
                attempt_id=None, jobs=str(Path(temp) / 'jobs.log'), agent_home=Path(temp))
            result = subprocess.CompletedProcess([], 65, '',
                '{"status":"blocked","reason":"unsafe-git-operation","detail":"cherry-pick"}\n')
            out = io.StringIO()
            with mock.patch.object(C, 'validate_runtime_requirements'), \
                 mock.patch.object(C, 'validate_route_mode_axes'), \
                 mock.patch.object(C.subprocess, 'run', return_value=result), \
                 redirect_stdout(out):
                self.assertEqual(C.validate_route_record(args, marker_gate=lambda *_: None), 65)
            self.assertIn('reason=unsafe-git-operation\n', out.getvalue())
            self.assertIn('detail=cherry-pick\n', out.getvalue())
            self.assertNotIn('reason=worker-route-validation-failed', out.getvalue())

    def test_every_wrapper_keeps_the_old_names_as_the_shared_functions(self):
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            for old, new in ALIASES.items():
                with self.subTest(harness=harness, name=old):
                    self.assertIs(getattr(wrapper, old), getattr(C, new))

    def test_three_wrapper_route_start_settles_resource_and_readers_stay_read_only(self):
        import dispatch_contract as DC
        import dispatch_owner_input as INPUT
        import route_authority as RA
        from unittest import mock

        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                fixture = FIX.TestSupervisorAdvance()
                fixture.setUp()
                lease_context = owner_input = None
                try:
                    route, route_file, jobs, registry, output = fixture._resume_fixture(ordinary=True)
                    supervisor = FIX.SUP
                    ledger = supervisor.ledger_for(route, jobs)
                    wrapper = load(harness)
                    owner_attempt = "att-owner-" + harness
                    owner_slug = "fixture-owner"
                    identity = supervisor.RR.proc_identity(os.getpid())
                    lease_path = DC.supervisor_lease_path(jobs, owner_attempt)
                    owner_metadata = {
                        "attempt_schema_version": "2", "dispatch_depth": "1",
                        "transport": "headless", "execution_surface": "registered-headless",
                        "registered_worker": "1", "fallback_hop": "same-harness-headless",
                        "worker_type": "owner", "unit": "_kernel/owner", "harness": "codex",
                        "runtime_sandbox": "workspace-write", "completion_delivery": "app-server-supervised",
                        "supervisor_lease": DC.SUPERVISOR_LEASE_KIND,
                        "supervisor_lease_file": str(lease_path),
                        "supervisor_lease_nonce": "d" * 64,
                        "attempt_id": owner_attempt, "pid": str(identity["pid"]),
                        "pid_start": identity["starttime"],
                        "owner_route_id": route["route_id"], "owner_route_hash": route["route_hash"],
                        "route_id": route["route_id"], "route_hash": route["route_hash"],
                        "parent_sid": "fixture-parent-session",
                        "capability": route["capability"], "capability_mode": route["capability_mode"],
                        "intensity": route["effective_intensity"],
                    }
                    owner_row = "\t".join(("2026-10-20T00:00:00Z", "open", str(fixture.base),
                        str(fixture.base), owner_slug,
                        ",".join(f"{key}={value}" for key, value in owner_metadata.items())))
                    with jobs.open("a", encoding="utf-8") as stream:
                        stream.write(owner_row + "\n")
                    lease_context = DC.hold_supervisor_lease(jobs, owner_attempt, lease_path)
                    lease_context.__enter__()
                    owner_input = INPUT.OwnerInput(
                        jobs, owner_attempt, "same-native", "codex-active-turn", lambda _: None,
                    )
                    resource_data = json.loads(registry.read_text())
                    resource_row = resource_data["runs"]["fixture-run"]
                    resource_row["parent_attempt_id"] = owner_attempt
                    resource_row["owner_wait"].update(
                        parent_attempt_id=owner_attempt, session_id="same-native",
                        route_id=route["route_id"], route_hash=route["route_hash"],
                        jobs=str(jobs.resolve()), owner_pid=str(identity["pid"]),
                        owner_start=identity["starttime"],
                    )
                    registry.write_text(json.dumps(resource_data))
                    armed_path = ledger.root / "armed/full-run.json"
                    armed = json.loads(armed_path.read_text())
                    armed["resource_binding"] = WAIT.resource_body_digest(resource_row)
                    armed_path.write_text(json.dumps(armed))
                    prepared = b'{"state":"prepared","runs":[{"status":"prepared"}]}\n'
                    (output / "run.json").write_bytes(prepared)
                    self.assertEqual(supervisor.poll_once(route, ledger)[0]["action"], "wait-next-resource")

                    node = next(row for row in route["nodes"] if row["id"] == "run-verify")
                    args = argparse.Namespace(
                        route_id=route["route_id"], route_hash=route["route_hash"],
                        route_node="run-verify", registry_digest=route["registry_digest"],
                        write_scope=";".join(node["write_scope"]), route_file=str(route_file),
                        worktree=str(fixture.base), artifact_root=str(route["artifact_root"]),
                        capability=route["capability"], capability_mode=route["capability_mode"],
                        intensity=route["effective_intensity"], unit=node["unit"],
                        model_role=node["role"], model_profile=node["model_profile"],
                        attempt_id="att-child-" + harness, jobs=jobs, agent_home=fixture.agent_home,
                        action="register", dispatch_depth=2, parent_slug=owner_slug,
                        parent_attempt_id=owner_attempt, parent_harness="codex",
                        parent_transport="headless", parent_sandbox="workspace-write",
                        subsession_id=None,
                    )
                    marker_path = jobs.parent / "completion" / route["route_id"] / "full-run.json"
                    def durable_snapshot():
                        paths = [ledger.journal_path, ledger.state_path, *sorted(ledger.claims_dir.glob("*.claim"))]
                        paths.append(marker_path)
                        return {str(path): path.read_bytes() if path.is_file() else None for path in paths}
                    before = durable_snapshot()

                    def fake_run(command, **kwargs):
                        return subprocess.CompletedProcess(command, 0, str(fixture.base) + "\n", "")

                    with mock.patch.object(C, "validate_runtime_requirements"), \
                         mock.patch.object(C, "validate_route_mode_axes"), \
                         mock.patch.object(C.subprocess, "run", side_effect=fake_run), \
                         mock.patch("subprocess.check_output", return_value=str(fixture.base)), \
                         mock.patch("review_input.preview_request_admission", return_value=None), \
                         redirect_stdout(io.StringIO()):
                        self.assertEqual(wrapper.validate_route_record(args), 0)
                        self.assertEqual(durable_snapshot(), before)
                        args.action = "dry-run"
                        self.assertEqual(wrapper.validate_route_record(args), 65)
                        self.assertEqual(durable_snapshot(), before)
                        args.action = "start"
                        self.assertEqual(wrapper.validate_route_record(args), 0)
                        admitted_marker = marker_path.read_bytes()
                        admitted_claims = ledger.claim_history()
                        self.assertEqual(len(admitted_claims), 1)
                        self.assertEqual(wrapper.validate_route_record(args), 0)
                        self.assertEqual(marker_path.read_bytes(), admitted_marker)
                        self.assertEqual(ledger.claim_history(), admitted_claims)
                        self.assertIsNone(RA.completion_gate(
                            args, "start", fixture.agent_home, jobs,
                            gate=wrapper.completion_marker_gate,
                        ))
                        self.assertEqual(marker_path.read_bytes(), admitted_marker)
                        self.assertEqual(ledger.claim_history(), admitted_claims)

                        # This is the same read-only completion callback the
                        # wrapper's prepared preclaim uses.
                        with Path(str(jobs) + ".lock").open("a", encoding="utf-8") as lock:
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                            lines = jobs.read_text(encoding="utf-8").splitlines()
                            wrapper.completion_marker_gate(
                                args.route_file, args.route_node, "start", fixture.agent_home,
                                jobs, registry_lines=lines, attempt_id=args.attempt_id,
                            )
                        self.assertEqual(marker_path.read_bytes(), admitted_marker)
                        self.assertEqual(ledger.claim_history(), admitted_claims)
                        self.assertEqual((output / "run.json").read_bytes(), prepared)
                        self.assertEqual(ledger.state()["nodes"]["full-run"]["state"], "STAGE_SUCCEEDED")
                finally:
                    if owner_input is not None:
                        owner_input.close()
                    if lease_context is not None:
                        lease_context.__exit__(None, None, None)
                    fixture.doCleanups()

    def test_a_few_behaviors(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(C.fail("x-reason", 64, detail="d"), 64)
        self.assertEqual(out.getvalue(), "check=failed\nreason=x-reason\ndetail=d\n")
        self.assertEqual(C.process_start_ticks(-1), "")
        owner = argparse.Namespace(owner_route_binding=None, route_file="r", route_id="i",
                                   route_hash="h", route_node="one-shot")
        self.assertEqual(C.supervisor_route(owner), ("r", "i", "h"))
        owner.route_node = "execute"
        self.assertIsNone(C.supervisor_route(owner))
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            with C.jobs_lock(jobs):
                self.assertTrue(Path(f"{jobs}.lock").exists())


    def test_the_harness_name_is_the_only_translation(self):
        from unittest import mock
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            with self.subTest(harness=harness):
                with mock.patch.object(C, "model_config_state", return_value=("s", "r")) as state:
                    self.assertEqual(wrapper._model_config_state(), ("s", "r"))
                state.assert_called_once_with(harness)
                args = argparse.Namespace()
                with mock.patch.object(C, "bind_internal_eligibility_probe") as probe:
                    wrapper.bind_internal_eligibility_probe(args)
                probe.assert_called_once_with(args, harness)

    def test_reexecs_between_sibling_releases_in_both_directions_for_each_harness(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            releases = Path(tmp) / "releases"
            releases.mkdir()
            release_a = releases / "vA"
            release_b = releases / "vB"
            self.make_release(release_a)
            self.make_release(release_b)
            argv = ["--start", "--slug", "space preserving value"]
            with mock.patch.dict(os.environ, {"AGENT_HOME": "/ambient/home"}, clear=False), \
                 mock.patch.object(C.os, "execv") as execv:
                for harness in ("claude", "codex", "opencode"):
                    for source, sealed in ((release_a, release_b), (release_b, release_a)):
                        with self.subTest(harness=harness, source=source.name, sealed=sealed.name):
                            self.assertEqual(C.select_execution_root(
                                source, sealed, harness, argv
                            ), sealed.resolve())
                            self.assertEqual(os.environ["AGENT_HOME"], str(sealed.resolve()))
                            self.assertEqual(
                                execv.call_args,
                                mock.call(sys.executable, [
                                    sys.executable,
                                    str(sealed / "adapters" / harness / "bin" / "dispatch-headless.py"),
                                    *argv,
                                ]),
                            )
                self.assertEqual(execv.call_count, 6)

    def test_reexec_skips_same_root_checkouts_other_installs_missing_markers_and_targets(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            releases = root / "managed" / "releases"
            releases.mkdir(parents=True)
            release_a = releases / "vA"
            release_b = releases / "vB"
            self.make_release(release_a)
            self.make_release(release_b)
            other_releases = root / "other" / "releases"
            other_releases.mkdir(parents=True)
            other = other_releases / "vC"
            self.make_release(other)
            checkout = root / "checkout"
            checkout.mkdir()
            with mock.patch.object(C.os, "execv") as execv:
                self.assertEqual(C.select_execution_root(release_a, release_a, "codex", []), release_a)
                self.assertEqual(C.select_execution_root(checkout, release_b, "codex", []), release_b)
                self.assertEqual(C.select_execution_root(release_a, other, "codex", []), other)
                marker = release_a / ".hearting-release.json"
                marker.unlink()
                self.assertEqual(C.select_execution_root(release_a, release_b, "codex", []), release_b)
                marker.write_text('{"schema":1}\n', encoding="utf-8")
                (release_b / "adapters" / "codex" / "bin" / "dispatch-headless.py").unlink()
                self.assertEqual(C.select_execution_root(release_a, release_b, "codex", []), release_b)
                self.assertEqual(C.select_execution_root(release_a, release_b, "invalid", []), release_b)
                execv.assert_not_called()

    def test_real_execv_reaches_the_sealed_sibling_release_for_each_harness(self):
        import subprocess

        wrapper_template = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path
from dispatch_wrapper_common import select_execution_root
root = Path(__file__).resolve().parents[3]
sealed = Path(os.environ["SEALED_LAUNCH_HOME"])
select_execution_root(root, sealed, "{harness}", sys.argv[1:])
Path(os.environ["REEXEC_RECEIPT"]).write_text(json.dumps({{
    "root": str(root), "agent_home": os.environ.get("AGENT_HOME"),
    "argv": sys.argv[1:], "pid": os.getpid(),
}}), encoding="utf-8")
"""
        argv = ["--slug", "argument with spaces", "--start"]
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp)
            releases = temp_root / "managed" / "releases"
            releases.mkdir(parents=True)
            release_a, release_b = releases / "vA", releases / "vB"
            self.make_release(release_a)
            self.make_release(release_b)
            for harness in ("claude", "codex", "opencode"):
                for release in (release_a, release_b):
                    wrapper = release / "adapters" / harness / "bin" / "dispatch-headless.py"
                    wrapper.write_text(wrapper_template.format(harness=harness), encoding="utf-8")
                for source, sealed in ((release_a, release_b), (release_b, release_a)):
                    with self.subTest(harness=harness, source=source.name, sealed=sealed.name):
                        receipt = temp_root / f"receipt-{harness}-{source.name}-{sealed.name}.json"
                        env = {
                            "PATH": os.environ.get("PATH", ""),
                            "HOME": str(temp_root / "home"),
                            "PYTHONPATH": str(ROOT / "utilities"),
                            "AGENT_HOME": str(source),
                            "SEALED_LAUNCH_HOME": str(sealed),
                            "REEXEC_RECEIPT": str(receipt),
                        }
                        process = subprocess.Popen(
                            [sys.executable, str(source / "adapters" / harness / "bin" /
                                               "dispatch-headless.py"), *argv],
                            cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                        )
                        stdout, stderr = process.communicate(timeout=10)
                        self.assertEqual(process.returncode, 0, stdout + stderr)
                        payload = json.loads(receipt.read_text(encoding="utf-8"))
                        self.assertEqual(payload["root"], str(sealed.resolve()))
                        self.assertEqual(payload["agent_home"], str(sealed.resolve()))
                        self.assertEqual(payload["argv"], argv)
                        self.assertEqual(payload["pid"], process.pid)

    # --- U2: the installed release is the execution root when it reads the route -------------

    def make_install(self, tmp, *, current, names=("vA", "vC"), reader=("vA", "vC")):
        """A managed install: releases/<name> with the pieces `installed_release` verifies."""
        data = Path(tmp) / "data"
        releases = data / "releases"
        for name in names:
            root = releases / name
            self.make_release(root)
            (root / "RELEASE_VERSION").write_text(name + "\n", encoding="utf-8")
            (root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
            (root / "core").mkdir()
            (root / "core" / "CORE.md").write_text("core\n", encoding="utf-8")
            (root / "utilities").mkdir()
            for stub in ("peer_obligations.py", "peer-steward.py"):
                (root / "utilities" / stub).write_text("\n", encoding="utf-8")
            (root / "tools" / "install").mkdir(parents=True)
            shutil_copy(ROOT / "tools" / "install" / "distribution.py",
                        root / "tools" / "install" / "distribution.py")
            if name in reader:
                shutil_copy(ROOT / "utilities" / "route_format.py",
                            root / "utilities" / "route_format.py")
        (data / "current").symlink_to(releases / current, target_is_directory=True)
        patcher = mock.patch.dict(os.environ, {"HARNESS_DATA_ROOT": str(data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return {name: (releases / name).resolve() for name in names}

    def write_route(self, tmp, **fields):
        record = {"schema_version": 2, "dispatch_contract_version": 3}
        record.update(fields)
        path = Path(tmp) / "route.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return str(path)

    def wrapper_of(self, release, harness):
        return str(release / "adapters" / harness / "bin" / "dispatch-headless.py")

    def test_the_installed_release_is_the_execution_root_for_an_inherited_older_home(self):
        # T1: the wrapper already runs the installed release C; the tree inherited A.
        with tempfile.TemporaryDirectory() as tmp:
            rel = self.make_install(tmp, current="vC")
            route = self.write_route(tmp)
            for harness in ("claude", "codex", "opencode"):
                for route_file in (route, None):
                    with self.subTest(harness=harness, route=bool(route_file)), \
                         mock.patch.dict(os.environ, {"AGENT_HOME": str(rel["vA"])}), \
                         mock.patch.object(C.os, "execv") as execv:
                        chosen = C.select_execution_root(
                            rel["vC"], rel["vA"], harness, ["--start"], route_file=route_file)
                        self.assertEqual(chosen, rel["vC"])
                        self.assertEqual(os.environ["AGENT_HOME"], str(rel["vC"]))
                        # N41/N40: later `resolve_agent_home()` readers (Codex projection, build-home)
                        # see the chosen root, not the inherited one.
                        self.assertEqual(resolve_agent_home().resolve(), rel["vC"])
                        execv.assert_not_called()

    def test_a_route_the_installed_release_cannot_read_stays_on_the_inherited_release(self):
        # T2 (kept protection): a version/format classification keeps the inherited release.
        with tempfile.TemporaryDirectory() as tmp:
            rel = self.make_install(tmp, current="vC")
            for fields in ({"dispatch_contract_version": 2}, {"schema_version": 1},
                           {"dispatch_evidence_scope_version": 9},
                           {"validation_basis": {"basis_version": 9}},
                           {"broker_contract_version": 2}):
                route = self.write_route(tmp, **fields)
                with self.subTest(fields=fields), \
                     mock.patch.dict(os.environ, {"AGENT_HOME": str(rel["vA"])}), \
                     mock.patch.object(C.os, "execv") as execv:
                    chosen = C.select_execution_root(
                        rel["vC"], rel["vA"], "codex", ["--start"], route_file=route)
                    self.assertEqual(chosen, rel["vA"])
                    self.assertEqual(os.environ["AGENT_HOME"], str(rel["vA"]))
                    execv.assert_called_once_with(sys.executable, [
                        sys.executable, self.wrapper_of(rel["vA"], "codex"), "--start"])

    def test_an_older_wrapper_moves_to_the_installed_release_only_when_that_release_reads_the_route(self):
        # T2b: wrapper root A (this code) inherited A; current names C.
        with tempfile.TemporaryDirectory() as tmp:
            rel = self.make_install(tmp, current="vC")
            route = self.write_route(tmp)
            moved = [mock.call(sys.executable, [
                sys.executable, self.wrapper_of(rel["vC"], "claude"), "--start"])]

            def choose(route_file):
                with mock.patch.dict(os.environ, {"AGENT_HOME": str(rel["vA"])}), \
                     mock.patch.object(C.os, "execv") as execv:
                    chosen = C.select_execution_root(
                        rel["vA"], rel["vA"], "claude", ["--start"], route_file=route_file)
                    return chosen, execv.call_args_list, os.environ["AGENT_HOME"]

            chosen, calls, home = choose(route)
            self.assertEqual((chosen, calls, home), (rel["vC"], moved, str(rel["vC"])))
            # No route file is "supported": the installed release still wins.
            chosen, calls, home = choose(None)
            self.assertEqual((chosen, calls, home), (rel["vC"], moved, str(rel["vC"])))
            # A record the installed release's own reader refuses, or cannot read: stay.
            reader = rel["vC"] / "utilities" / "route_format.py"
            reader.write_text("import sys\nprint('refused')\nsys.exit(65)\n", encoding="utf-8")
            self.assertEqual(choose(route), (rel["vA"], [], str(rel["vA"])))
            reader.write_text("import sys\nsys.exit(66)\n", encoding="utf-8")
            self.assertEqual(choose(route), (rel["vA"], [], str(rel["vA"])))
            # A release from before route_format cannot be asked, with or without a route file.
            reader.unlink()
            self.assertEqual(choose(route), (rel["vA"], [], str(rel["vA"])))
            self.assertEqual(choose(None), (rel["vA"], [], str(rel["vA"])))

    def test_selection_stops_after_one_move_and_never_returns_to_the_inherited_release_on_a_later_refusal(self):
        # T3 with real execv for each harness. The wrapper writes a receipt, then admission
        # (simulated) refuses; nothing sends the launch back to the inherited release.
        wrapper_template = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from dispatch_wrapper_common import select_execution_root
root = Path(__file__).resolve().parents[3]
chosen = select_execution_root(root, Path(os.environ["INHERITED_HOME"]), "{harness}", sys.argv[1:],
                               route_file=os.environ["ROUTE_FILE"])
with open(os.environ["RECEIPTS"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps({{"root": str(root), "chosen": str(chosen),
        "agent_home": os.environ.get("AGENT_HOME"), "pid": os.getpid()}}) + "\\n")
sys.exit(int(os.environ.get("ADMISSION_EXIT", "0")))
"""
        with tempfile.TemporaryDirectory() as tmp:
            rel = self.make_install(tmp, current="vC")
            for harness in ("claude", "codex", "opencode"):
                for release in rel.values():
                    Path(self.wrapper_of(release, harness)).write_text(
                        wrapper_template.format(harness=harness), encoding="utf-8")
            cases = (
                ("unsupported", {"dispatch_contract_version": 2}, "0", "vC", "vA"),
                ("supported-refused", {}, "65", "vC", "vC"),
            )
            for harness in ("claude", "codex", "opencode"):
                for label, fields, admission, start, expected in cases:
                    with self.subTest(harness=harness, case=label):
                        receipts = Path(tmp) / f"receipts-{harness}-{label}.jsonl"
                        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(Path(tmp) / "home"),
                               "PYTHONPATH": str(ROOT / "utilities"),
                               "HARNESS_DATA_ROOT": os.environ["HARNESS_DATA_ROOT"],
                               "AGENT_HOME": str(rel["vA"]), "INHERITED_HOME": str(rel["vA"]),
                               "ROUTE_FILE": self.write_route(tmp, **fields),
                               "RECEIPTS": str(receipts), "ADMISSION_EXIT": admission}
                        process = subprocess.Popen(
                            [sys.executable, self.wrapper_of(rel[start], harness), "--start"],
                            cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
                        stdout, stderr = process.communicate(timeout=20)
                        self.assertEqual(process.returncode, int(admission), stdout + stderr)
                        lines = [json.loads(line) for line in
                                 receipts.read_text(encoding="utf-8").splitlines()]
                        self.assertEqual(len(lines), 1, lines)  # one admission, one release
                        self.assertEqual(lines[0]["root"], str(rel[expected]))
                        self.assertEqual(lines[0]["agent_home"], str(rel[expected]))
                        self.assertEqual(lines[0]["pid"], process.pid)

    def test_owner_input_opens_only_for_a_supervised_owner(self):
        from unittest import mock
        args = argparse.Namespace(attempt_id="att-1")
        with mock.patch("dispatch_owner_input.initialize_owner_input") as init:
            C.initialize_owner_input_when(args, Path("/j"), supervised=False, input_kind="k")
            init.assert_not_called()
            C.initialize_owner_input_when(args, Path("/j"), supervised=True, input_kind="k")
            init.assert_called_once_with(Path("/j"), "att-1", "k")

    def test_diff_attribution_reads_the_exact_registry_it_was_given(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "route.json"
            route.write_text(json.dumps({"nodes": [{"id": "test"}]}), encoding="utf-8")
            custom = Path(tmp) / "custom-registry.log"
            args = argparse.Namespace(route_file=str(route), route_node="test", jobs=str(custom),
                                      agent_home=Path(tmp))
            with mock.patch.object(C, "diff_attribution_lines", return_value=["diff_base: x"]) as lines:
                self.assertEqual(C.diff_attribution_prompt(args), "- diff_base: x\n")
            self.assertEqual(lines.call_args.args[2], custom)
            args.jobs = None
            with mock.patch.dict("os.environ", {}, clear=False), \
                 mock.patch.dict("os.environ", {"AGENT_DISPATCH_JOBS": ""}), \
                 patch_split(C, "resolve_dispatch_state_root",
                                   side_effect=C.DispatchContractError("registry-ambiguous", "x")):
                self.assertEqual(C.diff_attribution_prompt(args), "")

    def test_the_reset_cache_is_best_effort(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "state" / "jobs.log"
            C.write_reset_cache(Path(tmp), "codex", "usage-limit", "12:00", jobs)
            self.assertTrue((jobs.parent / "usage-reset.codex").read_text().endswith(" usage-limit 12:00\n"))
            with patch_split(C, "dispatch_state_roots",
                                   side_effect=C.DispatchContractError("registry-ambiguous", "x")):
                C.write_reset_cache(Path(tmp), "claude", "usage-limit", "12:00")  # no raise


class WatcherLaunchFailureTest(unittest.TestCase):
    def setUp(self):
        import dispatch_contract as D
        self.D = D
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.jobs = self.base / "jobs.log"
        self.attempt = "att-watcher-failure"
        self.identity = {"pid": "99999996", "pid_start": "123", "pgid": "99999996",
                         "pid_ns": D.process_namespace_identity(),
                         "pid_observer_ns": D.process_namespace_identity()}
        self.meta = {**self.identity, "attempt_id": self.attempt,
                     "attempt_schema_version": "2", "dispatch_depth": "2",
                     "transport": "headless", "execution_surface": "registered-headless",
                     "registered_worker": "1", "fallback_hop": "same-harness-headless",
                     "worker_type": "stage", "launch_lifecycle": "detached", "launch_started": "1"}
        self.sibling = "2026-10-29\topen\t/r\t/w\tsibling\tattempt_id=att-sibling,opaque=unchanged\n"
        self.write()
        self.proc = mock.Mock(pid=99999996)
        self.proc.wait.side_effect = subprocess.TimeoutExpired("finite fake child", .5)
        self.delivery = mock.Mock()
        self.environment = mock.patch.dict(os.environ, {
            "AGENT_ARTIFACT_ROOT": str(self.base), "AGENT_DISPATCH_JOBS": str(self.jobs),
            "AGENT_RESOURCE_RUN_INDEX": str(self.base / "resource-index.json"),
            "COMPUTE_HOSTS_CONFIG": str(self.base / "compute.yaml")})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def write(self, status="open"):
        self.jobs.write_text("2026-10-29\t" + status + "\t/r\t/w\tworker\t" +
                             ",".join(f"{k}={v}" for k, v in self.meta.items()) + "\n" + self.sibling)

    def invoke(self, identity=None):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = C.watcher_launch_failure(
                self.jobs, self.attempt, self.proc, identity or self.identity,
                "reap-watch-launch-error", "original-watcher-reason", "original detail",
                materialize=self.delivery, fail=C.fail)
        self.assertEqual(code, 70)
        fields = dict(line.split("=", 1) for line in stream.getvalue().splitlines())
        self.assertEqual(fields["reason"], "original-watcher-reason")
        self.assertEqual(fields["detail"], "original detail")
        self.assertEqual(fields["child_spawned"], "1")
        self.assertEqual(fields["launch_started"], "1")
        return fields

    def test_wait_delay_keeps_cleanup_pending_then_existing_join_settles_same_row(self):
        import dispatch_completion_join as J
        with mock.patch("route_parent_close.stop_failed_launch") as stop, \
                patch_split(self.D, "_terminal_cleanup_values", return_value={}), \
                mock.patch.object(self.D, "resolve_attempt_cleanup", return_value={
                    "settled": False, "reason": "governed-leader-live"}):
            self.assertEqual(self.invoke()["cleanup_settled"], "0")
        stop.assert_called_once()
        self.proc.wait.assert_called_once_with(timeout=.5)
        self.proc.terminate.assert_not_called()
        self.proc.kill.assert_not_called()
        self.assertTrue(self.jobs.read_text().endswith(self.sibling))
        empty = self.D.ProcessGroupObservation("empty")
        with patch_split(self.D, "_proc_observation", return_value=("missing", "", "")), \
                patch_split(self.D, "process_group_observation", return_value=empty), \
                patch_split(self.D, "attempt_tagged_descendants", return_value=empty), \
                patch_split(self.D, "attempt_scan_namespace_authority", return_value=True):
            result = J.recover_receiptless_attempt(self.jobs, J.exact_attempt_row(self.jobs, self.attempt))
            self.assertTrue(result["settled"], result)
            before = self.jobs.read_bytes()
            self.assertTrue(J.recover_receiptless_attempt(
                self.jobs, J.exact_attempt_row(self.jobs, self.attempt))["settled"])
            self.assertEqual(self.jobs.read_bytes(), before)
        self.assertIn("launch_started=1", self.jobs.read_text())
        self.assertTrue(self.jobs.read_text().endswith(self.sibling))

    def test_binding_failure_has_no_numeric_signal_or_wait_fallback(self):
        before = self.jobs.read_bytes()
        for changes in ({"pid_start": "reused"}, {"pgid": "not-a-pgid"}, {"pid_ns": "foreign"}):
            with self.subTest(changes=changes), mock.patch("route_parent_close.stop_failed_launch") as stop:
                self.assertEqual(self.invoke({**self.identity, **changes})["cleanup_settled"], "0")
                stop.assert_not_called()
                self.assertEqual(self.jobs.read_bytes(), before)
        self.proc.wait.assert_not_called()
        self.delivery.assert_not_called()

    def test_unknown_resource_inventory_does_not_apply_cleanup_or_fabricate_settlement(self):
        with mock.patch("route_parent_close.stop_failed_launch", return_value="cleanup-resource-unverifiable"), \
                patch_split(self.D, "_terminal_cleanup_values", return_value={}), \
                mock.patch.object(self.D, "resolve_attempt_cleanup") as resolve:
            result = self.invoke()
        self.assertEqual(result["cleanup_settled"], "0")
        self.assertEqual(result["cleanup_reason"], "cleanup-resource-unverifiable")
        resolve.assert_not_called()

    def test_success_result_and_delivery_identity_are_preserved(self):
        self.meta.update(note="completed-marker", failure_class="pass", completion_marker="original-marker",
                         delivery_id="delivery-original", delivery_receipt_b64="original-receipt")
        self.write("done")
        before = self.jobs.read_bytes()
        with mock.patch("route_parent_close.stop_failed_launch") as stop, \
                mock.patch.object(self.D, "resolve_attempt_cleanup", return_value={
                    "settled": False, "reason": "governed-leader-live"}):
            self.assertEqual(self.invoke()["cleanup_settled"], "0")
        self.assertEqual(self.jobs.read_bytes(), before)
        stop.assert_not_called()
        self.delivery.assert_not_called()

    def test_row_cas_conflicts_and_late_success_never_grant_stop_authority(self):
        original = self.D.close_attempt_row_if
        for after in (False, True):
            for change in ({"note": "completed-marker", "failure_class": "pass"},
                           {"teardown_claim": "another-controller"}, {"pid_start": "456"}):
                with self.subTest(after=after, change=change):
                    self.write()
                    saved = []
                    def raced(*args, **kwargs):
                        if after:
                            result = original(*args, **kwargs)
                        row = self.jobs.read_text().splitlines()[0].split("\t")
                        meta = self.D.parse_registry_metadata(row[5]); meta.update(change)
                        if change.get("failure_class") == "pass": row[1] = "done"
                        row[5] = ",".join(f"{k}={v}" for k, v in meta.items())
                        self.jobs.write_text("\t".join(row) + "\n" + self.sibling)
                        saved.append(self.jobs.read_bytes())
                        return result if after else original(*args, **kwargs)
                    with mock.patch.object(self.D, "close_attempt_row_if", side_effect=raced), \
                            patch_split(self.D, "_terminal_cleanup_values", return_value={}), \
                            mock.patch("route_parent_close.stop_failed_launch") as stop:
                        self.assertEqual(self.invoke()["cleanup_settled"], "0")
                    stop.assert_not_called()
                    self.assertEqual(self.jobs.read_bytes(), saved[0])

    def test_foreground_sealed_exit_is_preserved_byte_for_byte(self):
        for exit_code, failure in ((0, ""), (7, "exit-7")):
            self.meta.update(dispatch_depth="1", worker_type="review", launch_lifecycle="foreground-scoped")
            self.write()
            seal = self.D.seal_foreground_result(
                self.jobs, self.attempt, self.proc.pid, self.identity["pid_start"], self.proc.pid,
                exit_code=exit_code, failure=failure, group_empty=True)
            before = self.jobs.read_bytes()
            with mock.patch("route_parent_close.stop_failed_launch") as stop:
                self.assertEqual(self.invoke()["cleanup_reason"], "cleanup-terminal-result-required")
            self.assertEqual(self.jobs.read_bytes(), before)
            current = self.D.parse_registry_metadata(self.jobs.read_text().splitlines()[0].split("\t")[5])
            self.assertEqual({k: current[k] for k in seal.values}, dict(seal.values))
            stop.assert_not_called()
        self.delivery.assert_not_called()


class WatcherRealCleanupTest(unittest.TestCase):
    def test_term_ignoring_owned_child_is_killed_waited_and_settled(self):
        import dispatch_contract as D
        import dispatch_completion_join as J
        import signal
        from route_parent_close import _signal
        temporary = tempfile.TemporaryDirectory(prefix="watcher-exact-child-")
        temporary._finalizer.detach()
        base = Path(temporary.name)
        jobs = base / "jobs.log"
        attempt = unique_attempt_id("att-real-watcher-cleanup")
        children = []

        def finish():
            for proc, start in children:
                if start:
                    _signal(proc.pid, start, signal.SIGKILL)
                proc.wait(timeout=5)
                proc.stdout.close()
            temporary.cleanup()

        self.addCleanup(finish)
        env = {**os.environ, "AGENT_ARTIFACT_ROOT": str(base), "AGENT_DISPATCH_JOBS": str(jobs),
               "AGENT_RESOURCE_RUN_INDEX": str(base / "resource-index.json"),
               "COMPUTE_HOSTS_CONFIG": str(base / "compute.yaml"), "XDG_STATE_HOME": str(base / "state")}
        with mock.patch.dict(os.environ, env, clear=True):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                 "print('READY',flush=True); time.sleep(3)"],
                env={**env, D.ATTEMPT_DESCENDANT_ENV: attempt}, stdout=subprocess.PIPE, start_new_session=True)
            children.append((proc, D.process_start_ticks(proc.pid)))
            self.assertEqual(proc.stdout.readline(), b"READY\n")
            identity = D.process_launch_identity(proc.pid)
            meta = {**identity, "attempt_id": attempt, "attempt_schema_version": "2", "dispatch_depth": "2",
                    "transport": "headless", "execution_surface": "registered-headless", "registered_worker": "1",
                    "fallback_hop": "same-harness-headless", "worker_type": "stage", "launch_lifecycle": "detached",
                    "launch_started": "1"}
            sibling = "2026-10-29\topen\t/r\t/w\tsibling\tattempt_id=att-other,opaque=unchanged\n"
            jobs.write_text("2026-10-29\topen\t" + str(base) + "\t" + str(base) + "\tworker\t" +
                            ",".join(f"{k}={v}" for k, v in meta.items()) + "\n" + sibling)
            spec = importlib.util.spec_from_file_location("watcher_actor_scope", ROOT / "utilities/dispatch_registry.test.py")
            fixture = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fixture)
            stream = io.StringIO()
            # Existing controlled-actor census keeps unrelated host procfs
            # churn outside this synthetic namespace; signals and wait are real.
            with fixture.fixture_process_scope(jobs), redirect_stdout(stream):
                code = C.watcher_launch_failure(
                    jobs, attempt, proc, identity, "reap-watch-launch-error", "reap-watch-launch-failed", "synthetic",
                    materialize=mock.Mock(), fail=C.fail)
                self.assertEqual(code, 70)
                self.assertEqual(proc.returncode, -signal.SIGKILL)
                self.assertIn("cleanup_settled=1", stream.getvalue())
                before = jobs.read_bytes()
                self.assertTrue(J.recover_receiptless_attempt(jobs, J.exact_attempt_row(jobs, attempt))["settled"])
                self.assertEqual(jobs.read_bytes(), before)
                self.assertTrue(jobs.read_text().endswith(sibling))
            print(stream.getvalue(), end="")


class CloseJobRowTest(unittest.TestCase):
    def row(self, status="open", slug="slug", worktree="/wt", pipe="attempt_schema_version=2"):
        return f"2026-10-07T00:00:00Z\t{status}\t/repo\t{worktree}\t{slug}\t{pipe}\n"

    def test_the_slug_path_flips_the_open_row_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text(self.row(), encoding="utf-8")
            from unittest import mock
            materialize = mock.Mock()
            self.assertTrue(C.close_job_row(jobs, "slug", "/wt", "limit", "", materialize=materialize))
            line = jobs.read_text(encoding="utf-8")
            self.assertIn("\tdone\t", line)
            self.assertIn("note=dead-limit", line)
            materialize.assert_not_called()
            self.assertFalse(C.close_job_row(jobs, "slug", "/wt", "limit", "", materialize=materialize))

    def test_capacity_and_reset_ride_the_same_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text(self.row(), encoding="utf-8")
            from unittest import mock
            self.assertTrue(C.close_job_row(jobs, "slug", "/wt", "capacity", "3pm", materialize=mock.Mock()))
            line = jobs.read_text(encoding="utf-8")
            self.assertIn("failure_class=capacity,detected_by=anchored-early-exit", line)
            self.assertIn("reset=3pm", line)

    def test_every_wrapper_injects_its_own_materialize_at_call_time(self):
        # foreground_terminal_outcome patches the wrapper's
        # materialize_after_terminal_close in place; the delegation must look
        # it up when called, not when imported.
        import ast
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text(self.row(), encoding="utf-8")
            for harness in ("claude", "codex", "opencode"):
                wrapper = load(harness)
                tree = ast.parse((ROOT / "adapters" / harness / "bin" / "dispatch-headless.py")
                                 .read_text(encoding="utf-8"))
                delegation = next(n for n in tree.body
                                  if isinstance(n, ast.FunctionDef) and n.name == "close_job_row")
                with self.subTest(harness=harness):
                    self.assertIn("WRAPPER_COMMON.close_job_row", ast.unparse(delegation))
                    self.assertIn("materialize=materialize_after_terminal_close", ast.unparse(delegation))
                    with mock.patch.object(wrapper, "materialize_after_terminal_close") as delivery, \
                         mock.patch.object(C, "close_attempt_row", return_value=True):
                        self.assertTrue(wrapper.close_job_row(jobs, "s", "/w", "limit", "", "att-1"))
                    delivery.assert_called_once_with(jobs, "att-1")


class AttachSummaryOwnerTest(unittest.TestCase):
    def args(self, attempt_id="att-1", review=None):
        return argparse.Namespace(
            attempt_id=attempt_id,
            worktree="/worktree",
            worker_runtime_env={"CLAUDE_CONFIG_DIR": "/prepared/home"},
            jobs_path=Path("/state/jobs.log"),
            review_output_binding=review,
            review_governed_lease_nonce="n" * 8,
        )

    def test_review_binding_rides_along_or_stays_empty(self):
        from unittest import mock
        launcher = mock.Mock(return_value={"summary_owner": "s"})
        identity = {"pid": "4242", "pid_start": "900"}
        result = C.attach_summary_owner(
            self.args(), Path("/t.jsonl"), Path("/p.txt"), identity,
            harness="codex", summary_launcher=launcher, runtime_home="/prepared/home")
        self.assertEqual(result, {"summary_owner": "s"})
        kwargs = launcher.call_args.kwargs
        self.assertEqual((kwargs["harness"], kwargs["target_pid"], kwargs["target_start"]),
                         ("codex", 4242, "900"))
        self.assertIsNone(kwargs["review_artifact_root"])
        self.assertEqual((kwargs["runtime_home"], kwargs["attempt_cwd"]),
                         ("/prepared/home", "/worktree"))
        self.assertEqual(kwargs["jobs"], Path("/state/jobs.log"))
        review = {"artifact_root": "/a", "cycle_id": "cyc", "producer_id": "p"}
        C.attach_summary_owner(
            self.args(review=review), Path("/t.jsonl"), Path("/p.txt"), identity,
            harness="claude", summary_launcher=launcher)
        kwargs = launcher.call_args.kwargs
        self.assertEqual((kwargs["review_artifact_root"], kwargs["review_cycle_id"]),
                         ("/a", "cyc"))
        self.assertEqual(kwargs["review_lease_nonce"], "n" * 8)

    def test_every_wrapper_injects_its_launcher_at_call_time(self):
        from unittest import mock
        identity = {"pid": "4242", "pid_start": "900"}
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            with self.subTest(harness=harness):
                with mock.patch.object(wrapper, "launch_summary_owner", return_value={}) as launch:
                    wrapper.attach_summary_owner(self.args(), Path("/t"), Path("/p"), identity)
                self.assertEqual(launch.call_args.kwargs["harness"], harness)
                self.assertEqual(launch.call_args.kwargs["attempt_id"], "att-1")
                # Every harness's supervisor gets the registry its worker gets.
                self.assertEqual(launch.call_args.kwargs["jobs"], Path("/state/jobs.log"))
class ValidateRouteRecordTest(unittest.TestCase):
    def args(self, tmp, **overrides):
        values = dict(
            route_id="rt-1", route_hash="sha256:x", route_node="execute",
            registry_digest="sha256:d", write_scope="source/**",
            route_file=str(Path(tmp) / "route.json"), worktree=str(tmp),
            artifact_root=str(tmp), capability="autopilot-code", intensity="standard",
            unit="_kernel/owner", action="register", model_role="", model_profile="",
            attempt_id="att-1", agent_home=Path(tmp), jobs=None,
        )
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_early_decisions_read_the_same_way(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as tmp:
            bare = self.args(tmp, route_file=None, route_id=None, route_hash=None,
                             route_node=None, registry_digest=None)
            self.assertEqual(C.validate_route_record(bare, marker_gate=lambda *a, **k: None), 0)
            out = io.StringIO()
            with redirect_stdout(out):
                code = C.validate_route_record(
                    self.args(tmp, route_file=None), marker_gate=lambda *a, **k: None)
            self.assertEqual(code, 65)
            self.assertIn("route-record-required", out.getvalue())
            out = io.StringIO()
            with redirect_stdout(out):
                code = C.validate_route_record(
                    self.args(tmp, write_scope=None), marker_gate=lambda *a, **k: None)
            self.assertEqual(code, 65)
            self.assertIn("route-metadata-missing", out.getvalue())
            (Path(tmp) / "route.json").write_text('{"schema_version": 1}', encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                code = C.validate_route_record(self.args(tmp), marker_gate=lambda *a, **k: None)
            self.assertEqual(code, 65)
            self.assertIn("legacy-broker-route-read-only", out.getvalue())

    def test_every_wrapper_injects_its_marker_gate_at_call_time(self):
        # sd45 and review_input patch the wrapper's completion_marker_gate;
        # the delegation must look it up when called, not when imported. The
        # admission itself asks route_authority at call time too (PR #299
        # review), so patching those names reaches the shared call.
        import ast
        import route_authority
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "route.json").write_text(
                json.dumps({"schema_version": 2, "nodes": []}), encoding="utf-8")
            for harness in ("claude", "codex", "opencode"):
                wrapper = load(harness)
                delegation = next(
                    n for n in ast.parse((ROOT / "adapters" / harness / "bin" / "dispatch-headless.py")
                                         .read_text(encoding="utf-8")).body
                    if isinstance(n, ast.FunctionDef) and n.name == "validate_route_record")
                with self.subTest(harness=harness):
                    self.assertIn("WRAPPER_COMMON.validate_route_record", ast.unparse(delegation))
                    self.assertIn("marker_gate=completion_marker_gate", ast.unparse(delegation))
                    with patch_split(wrapper, "completion_marker_gate") as marker, \
                         mock.patch.object(C, "validate_runtime_requirements"), \
                         mock.patch.object(C, "validate_route_mode_axes"), \
                         mock.patch.object(route_authority, "completion_gate", return_value=None) as completion, \
                         mock.patch.object(route_authority, "prelaunch_registry", return_value=Path("/j/jobs.log")), \
                         mock.patch.object(C, "subprocess") as proc:
                        proc.run.return_value.returncode = 0
                        proc.run.return_value.stdout = "{}"
                        proc.run.return_value.stderr = ""
                        rc = wrapper.validate_route_record(self.args(tmp))
                    self.assertEqual(rc, 0)
                    self.assertIn("--launch-phase", proc.run.call_args.args[0])
                    command = proc.run.call_args.args[0]
                    self.assertEqual(command[command.index("--jobs") + 1], "/j/jobs.log")
                    self.assertEqual(completion.call_args.args[3], Path("/j/jobs.log"))
                    self.assertIs(completion.call_args.kwargs["gate"], marker)


class ParentCompletionTest(unittest.TestCase):
    def test_every_wrapper_injects_its_parent_hooks_at_call_time(self):
        # dispatch_parent_completion.test and the sd45 suites patch the
        # wrapper's probe/launch/annotate names; the delegations must look
        # them up when called, not when imported.
        from unittest import mock
        import dispatch_parent_completion as parent_completion
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            with self.subTest(harness=harness):
                args = argparse.Namespace()
                with mock.patch.object(wrapper, "probe_managed_codex_parent") as probe, \
                     mock.patch.object(parent_completion, "resolve_parent_completion_delivery",
                                       return_value="poll-fallback") as resolve:
                    self.assertEqual(wrapper.resolve_parent_completion_delivery(args), "poll-fallback")
                    self.assertIs(resolve.call_args.kwargs["probe"], probe)
                bound = argparse.Namespace()
                with mock.patch.object(wrapper, "probe_managed_codex_parent") as probe, \
                     mock.patch.object(parent_completion, "resolve_parent_completion_delivery",
                                       return_value="codex-native-queue") as resolve:
                    wrapper.bind_parent_completion_delivery(bound)
                    self.assertEqual(bound.parent_completion_delivery, "codex-native-queue")
                    self.assertIs(resolve.call_args.kwargs["probe"], probe)
                with mock.patch.object(wrapper, "launch_codex_queue_completion_sidecar") as launch, \
                     mock.patch.object(wrapper, "annotate_attempt_row") as annotate, \
                     mock.patch.object(parent_completion, "launch_parent_completion_sidecar") as sidecar:
                    wrapper.launch_parent_completion_sidecar(args, Path("/tmp/jobs"))
                    self.assertIs(sidecar.call_args.kwargs["launch"], launch)
                    self.assertIs(sidecar.call_args.kwargs["annotate"], annotate)

    def test_every_wrapper_retains_the_runner_duty_for_an_opencode_parent(self):
        # The delivery kind is the parent's: an OpenCode parent's execution
        # launched through the Claude, Codex or OpenCode worker wrapper must
        # leave the runner duty at this shared pre-spawn point. A parent of
        # any other kind leaves none.
        import dispatch_registry_cache
        import peer_obligations
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "jobs.log"
            rows = []
            for harness in ("claude", "codex", "opencode"):
                rows.append(
                    "t\topen\t/repo\t/wt\tchild\t"
                    "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    "fallback_hop=same-harness-headless,worker_type=stage,unit=qa/test,"
                    "launch_claimed=1,launch_outcome=never-launched,"
                    "parent_completion_delivery=opencode-turn,"
                    f"attempt_id=att-parent-duty-{harness},"
                    f"parent_sid=ses-parent-duty-{harness},harness=opencode\n")
            jobs.write_text("".join(rows), encoding="utf-8")
            dispatch_registry_cache.clear_cache()
            self.addCleanup(dispatch_registry_cache.clear_cache)
            store = peer_obligations.ObligationStore(root)

            def duties_for(attempt):
                return [duty for duty in store.list()
                        if (duty.get("intent") or {}).get("kind") == "registered-batch"
                        and (duty.get("intent") or {}).get("identity", {}).get("attempt_id") == attempt]

            for harness in ("claude", "codex", "opencode"):
                wrapper = load(harness)
                with self.subTest(harness=harness):
                    args = argparse.Namespace(
                        attempt_id=f"att-parent-duty-{harness}",
                        parent_session_id=f"ses-parent-duty-{harness}",
                        parent_completion_delivery="opencode-turn")
                    wrapper.launch_parent_completion_sidecar(args, jobs)
                    retained = duties_for(args.attempt_id)
                    self.assertEqual(len(retained), 1)
                    self.assertEqual(retained[0]["intent"]["carrier"], "opencode-turn")
                    # The shared delegation still ran: the sidecar state the
                    # common launcher sets is not skipped for this kind.
                    self.assertEqual(args.managed_sidecar_state, "not-selected")

            other = argparse.Namespace(
                attempt_id="att-parent-duty-claude",
                parent_session_id="ses-parent-duty-claude",
                parent_completion_delivery="poll-fallback")
            before = len(duties_for(other.attempt_id))
            wrapper = load("claude")
            with mock.patch.object(wrapper, "launch_codex_queue_completion_sidecar") as launch, \
                    mock.patch.object(wrapper, "annotate_attempt_row"):
                wrapper.launch_parent_completion_sidecar(other, jobs)
            launch.assert_not_called()
            self.assertEqual(other.managed_sidecar_state, "not-selected")
            self.assertEqual(len(duties_for(other.attempt_id)), before)
class ReviewLeaseTest(unittest.TestCase):
    def args(self, lifecycle):
        return argparse.Namespace(
            review_output="/out.md",
            review_output_binding={"cycle_id": "cyc", "output_path": "/out.md"},
            watchdog_budget=60, attempt_id="att-1",
            review_governed_lease_nonce="n" * 8, artifact_root="/art",
            launch_lifecycle=lifecycle, review_watchdog_handle=object(),
        )

    def test_every_wrapper_injects_its_admission_hooks_at_call_time(self):
        # reviewer_report_binding patches the wrapper's acquire_* and witness
        # names; the delegation must look them up when called, not imported.
        from unittest import mock
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            for lifecycle, name in (
                (wrapper.DETACHED, "acquire_review_admission"),
                (wrapper.FOREGROUND_SCOPED, "acquire_foreground_review_admission"),
            ):
                with self.subTest(harness=harness, admission=name):
                    with mock.patch.object(wrapper, name, return_value="admission") as acquire:
                        result = wrapper.acquire_review_lease_after_claim(
                            self.args(lifecycle), Path("/tmp/jobs"),
                            {"pid": "1", "pid_start": "2"})
                    self.assertEqual(result, "admission")
                    self.assertIs(acquire.call_args.kwargs["lease_acquire"], wrapper.review_lease_acquire)
                    self.assertIs(acquire.call_args.kwargs["budget"], self.args(lifecycle).watchdog_budget)
                    # The witness probe resolves the wrapper's name when it is
                    # called (the reviewer_report_binding pattern).
                    with patch_split(wrapper, "review_governed_lease_is_held", return_value=True):
                        self.assertFalse(acquire.call_args.kwargs["witness_probe"]())
class ModelPolicyTest(unittest.TestCase):
    def test_model_policy_reads_the_wrappers_harness_and_error(self):
        from unittest import mock
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            with self.subTest(harness=harness):
                with mock.patch.object(C, "resolve_config", return_value=({"a": "b"}, None)) as resolve:
                    self.assertEqual(wrapper._model_policy(), {"a": "b"})
                self.assertEqual(resolve.call_args.args[0], harness)
                with mock.patch.object(C, "resolve_config", side_effect=C.ModelConfigError("x")):
                    with self.assertRaises(wrapper.ModelSelectionError) as caught:
                        wrapper._model_policy()
                self.assertEqual(caught.exception.reason, "dispatch-model-policy-unavailable")

    def test_require_headless_model_uses_the_wrappers_policy_and_error(self):
        from unittest import mock
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            with self.subTest(harness=harness):
                with mock.patch.object(C, "headless_model_refusal", return_value=("r", "m")):
                    with self.assertRaises(wrapper.ModelSelectionError) as caught:
                        wrapper._require_headless_model("m", "src")
                self.assertEqual((caught.exception.reason, caught.exception.args[0]), ("r", "m"))
                with mock.patch.object(wrapper, "_model_policy", return_value={}) as policy, \
                     mock.patch.object(C, "headless_model_refusal", return_value=None):
                    wrapper._require_headless_model("m", "src")
                policy.assert_called_once_with()

    def test_main_session_only_model_uses_the_wrappers_policy(self):
        from unittest import mock
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            with self.subTest(harness=harness):
                with mock.patch.object(wrapper, "_model_policy", return_value={"a": "b"}) as policy, \
                     mock.patch.object(C, "main_session_only_models", return_value="m") as models, \
                     mock.patch.object(C, "restricted_model", return_value=True) as restricted:
                    self.assertTrue(wrapper._main_session_only_model("m"))
                policy.assert_called_once_with()
                self.assertEqual(models.call_args.args, ({"a": "b"},))
                self.assertEqual(restricted.call_args.args, ("m", "m"))

    def test_main_session_only_policy_state_uses_the_wrappers_policy_and_error(self):
        from unittest import mock
        for harness in ("claude", "codex", "opencode"):
            wrapper = load(harness)
            with self.subTest(harness=harness):
                with mock.patch.object(wrapper, "_model_policy", return_value={}) as policy, \
                     mock.patch.object(C, "main_session_only_state", return_value="declared"):
                    self.assertEqual(wrapper._main_session_only_policy_state(), "declared")
                policy.assert_called_once_with()
                with mock.patch.object(wrapper, "_model_policy",
                                       side_effect=wrapper.ModelSelectionError("r", "x")) as policy:
                    self.assertEqual(wrapper._main_session_only_policy_state(), "unavailable")
                policy.assert_called_once_with()


class CompletionPolicyTest(unittest.TestCase):
    def test_owner_classification_preserves_depth_type_and_intensity(self):
        for harness in ("claude", "codex"):
            wrapper = load(harness)
            self.assertIs(wrapper._registered_owner, C.registered_owner)
            for depth in (0, 1, 2):
                for worker_type in ("owner", "stage", "review", "support"):
                    for intensity in ("direct", "quick", "standard", "strong", "thorough", "adversarial"):
                        args = argparse.Namespace(dispatch_depth=depth, worker_type=worker_type, intensity=intensity)
                        with self.subTest(harness=harness, depth=depth, worker_type=worker_type, intensity=intensity):
                            owner = depth == 1 and worker_type == "owner"
                            self.assertEqual(wrapper._registered_owner(args), owner)
                            self.assertEqual(wrapper._completion_owner(args), owner and intensity in {
                                "standard", "strong", "thorough", "adversarial"})

    def test_completion_owner_looks_up_the_wrappers_classifier_at_call_time(self):
        from unittest import mock
        for harness in ("claude", "codex"):
            wrapper = load(harness)
            with self.subTest(harness=harness), \
                 mock.patch.object(wrapper, "_registered_owner", return_value=False) as registered:
                args = argparse.Namespace()  # no intensity access after the false classifier
                self.assertFalse(wrapper._completion_owner(args))
                registered.assert_called_once_with(args)

    def test_async_policy_preserves_deny_dependency_and_supervised_short_circuit(self):
        from unittest import mock
        wrapper = load("claude")
        for delivery in (None, "one-shot", "poll-fallback", "session-resume-supervised"):
            for denied in ((), ("Monitor",)):
                args = argparse.Namespace()
                if delivery is not None:
                    args.resolved_completion_delivery = delivery
                with self.subTest(delivery=delivery, denied=denied), \
                     mock.patch.object(wrapper, "_async_deny_tools", return_value=denied) as deny:
                    expected = ("runtime-supervised" if delivery == "session-resume-supervised"
                                else "deny-proven" if denied else "unsupported")
                    self.assertEqual(wrapper._async_wait_policy(args), expected)
                    if delivery == "session-resume-supervised":
                        deny.assert_not_called()
                    else:
                        deny.assert_called_once_with(args)

    def test_completion_state_remains_below_the_exact_registry_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "custom-state" / "jobs.log"
            for harness in ("claude", "codex"):
                wrapper = load(harness)
                self.assertIs(wrapper.completion_state_path, C.completion_state_path)
                for attempt in (None, "", "att-exact_1.2-3"):
                    args = argparse.Namespace(jobs_path=jobs, attempt_id=attempt)
                    filename = f"{attempt}.json" if attempt else "preview-only.json"
                    with self.subTest(harness=harness, attempt=attempt):
                        self.assertEqual(wrapper.completion_state_path(args),
                                         jobs.parent / "supervisor-state" / filename)
                for attempt in ("att-../../outside", "att-", "foreign", "att-" + "x" * 241):
                    with self.subTest(harness=harness, attempt=attempt), \
                         self.assertRaises(C.DispatchContractError) as error:
                        wrapper.completion_state_path(argparse.Namespace(jobs_path=jobs, attempt_id=attempt))
                    self.assertEqual(error.exception.reason, "completion-state-attempt-invalid")
            self.assertFalse(jobs.parent.exists())  # path selection does not write state


class RegistrationFenceTest(unittest.TestCase):
    def test_every_wrapper_registers_behind_the_terminal_claim_fence(self):
        import ast
        shared = next(n for n in ast.parse((ROOT / "utilities" / "dispatch_wrapper_common.py").read_text(encoding="utf-8")).body
                      if isinstance(n, ast.FunctionDef) and n.name == "append_job")
        claims = [n for n in ast.walk(shared) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "claim"]
        self.assertEqual(len(claims), 1)
        self.assertIn("mutation_precheck", {k.arg for k in claims[0].keywords})
        self.assertIn("ensure_terminal_claim_absent", ast.unparse(shared))
        for harness in ("claude", "codex", "opencode"):
            tree = ast.parse((ROOT / "adapters" / harness / "bin" / "dispatch-headless.py").read_text(encoding="utf-8"))
            append_job = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "append_job")
            with self.subTest(harness=harness):
                self.assertIn("WRAPPER_COMMON.append_job(", ast.unparse(append_job))


class SameRowTest(unittest.TestCase):
    """The same launch writes the same row on every harness, apart from the
    values each adapter declares as its own."""

    def args(self, tmp: Path):
        from types import SimpleNamespace
        settings = {"source": "role", "role": "deep maker", "profile": "unsealed", "tier": "deep",
                    "granularity": "legacy", "model": "m", "effort": "high", "reasoning": "high",
                    "variant": "high"}
        return argparse.Namespace(
            worktree=str(tmp), repository_identity="/repo", capability="autopilot-code", capability_mode="dev", qa="standard",
            intensity="standard", dispatch_depth=1, execution_surface="registered-headless",
            registered_worker=1, fallback_hop="same-harness-headless", parent_slug=None,
            parent_binding=None, parent_session_id=None, worker_role=None, worker_mode=None,
            worker_type="owner", launch_lifecycle_resolution=SimpleNamespace(metadata=lambda: {}),
            assigned_contract="autopilot-code", unit=None, review_output=None, capability_owner=None,
            owner_harness=None, route_file=None, route_id=None, route_hash=None, route_node=None,
            registry_digest=None, write_scope=None, completion_gate=None, harness_affinity=None,
            explicit_adapter=None, resolved_model_settings=settings,
            resolved_completion_delivery="session-resume-supervised", completion_delivery_reason="ok",
            parent_completion_delivery="poll-fallback", parent_completion_reason="fixture",
            artifact_root=str(tmp), log_path=str(tmp / "log"), agent_home=str(tmp), attempt_id="att-1",
            launch_authority="conductor", fallback_ordinal=0, capacity_retry=0, broker_request_id=None,
            action="register", slug="fixture",
        )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def row(self, harness, repository_kind=None, **kwargs):
        from unittest import mock
        claimed = []
        tmp = self.tmp
        with \
             mock.patch.object(C.subprocess, "check_output", return_value="/repo\n"), \
             mock.patch.object(C, "sealed_launch_home", return_value="/home"), \
             mock.patch.object(C, "workflow_completion_receipt", return_value=""), \
             mock.patch.object(C, "stage_session_metadata", return_value=""), \
             mock.patch.object(C, "route_node_leg_fields", return_value=("-", "-")), \
             mock.patch.object(C, "secrets") as secrets_, \
             mock.patch("review_input.registration_fragment", return_value=""), \
             mock.patch("dispatch_replacement.seal_launch_input", return_value=""):
            secrets_.token_hex.return_value = "nonce"
            args = self.args(Path(tmp))
            if repository_kind is not None:
                args.repository_kind = repository_kind
            C.append_job(Path(tmp) / "jobs.log", args, harness=harness,
                         claim=lambda jobs, attempt, row, **kw: claimed.append((row, kw)) or True,
                         marker_gate=None, **kwargs)
        row, kw = claimed[0]
        self.assertIn("mutation_precheck", kw)
        fields = dict(part.split("=", 1) for part in row.split("\t")[5].split(","))
        return fields

    def test_diversity_registration_has_one_source_and_real_launch_writer_accepts_it(self):
        import dispatch_contract as D
        for harness, effort in (("claude", "effort"), ("codex", "reasoning"), ("opencode", "variant")):
            with self.subTest(harness=harness):
                jobs = Path(self.tmp) / (harness + ".log")
                args = self.args(Path(self.tmp))
                args.attempt_id = "att-diversity-" + harness
                args.parent_attempt_id = None
                args.resolved_completion_delivery = "poll-fallback"
                args.resolved_model_settings["source"] = "profile+diversity"
                args.profile_selection_receipt = {
                    "model_source": "profile+diversity", "model_diversity": "rotated"}
                with mock.patch.object(C, "sealed_launch_home", return_value=str(ROOT)), \
                     mock.patch.object(C, "workflow_completion_receipt", return_value=""), \
                     mock.patch.object(C, "stage_session_metadata", return_value=""), \
                     mock.patch.object(C, "route_node_leg_fields", return_value=("-", "-")), \
                     mock.patch("review_input.registration_fragment", return_value=""), \
                     mock.patch("dispatch_replacement.seal_launch_input", return_value=""):
                    self.assertTrue(C.append_job(jobs, args, harness=harness,
                        runtime_sandbox="workspace-write", effort_key=effort,
                        claim=D.claim_attempt_row, marker_gate=None))
                raw = jobs.read_text().split("\t", 5)[5].split(",")
                children = []
                def spawn(fd):
                    child = subprocess.Popen([sys.executable, "-c",
                        "import os,sys,time; os.read(int(sys.argv[1]),16); time.sleep(30)", str(fd)],
                        pass_fds=(fd,), start_new_session=True)
                    children.append(child)
                    return child
                try:
                    child, _identity = D.spawn_claimed_attempt(
                        jobs, args.attempt_id, parent_binding=None, spawn=spawn)
                    D.mark_attempt_launch_started(jobs, args.attempt_id, child.pid)
                    self.assertIn("launch_started=1", jobs.read_text())
                    self.assertEqual([part for part in raw if part.startswith("model_source=")],
                                     ["model_source=profile+diversity"])
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.terminate()
                        child.wait(timeout=5)
                self.assertTrue(D.close_attempt_row(jobs, args.attempt_id, "dead-exact-pid"))

    def _append_started(self, stdout, *, action="start", claimed=True):
        with mock.patch.object(C.subprocess, "check_output", return_value="/repo\n"), \
             mock.patch.object(C, "sealed_launch_home", return_value="/home"), \
             mock.patch.object(C, "workflow_completion_receipt", return_value=""), \
             mock.patch.object(C, "stage_session_metadata", return_value=""), \
             mock.patch.object(C, "route_node_leg_fields", return_value=("-", "-")), \
             mock.patch("review_input.registration_fragment", return_value=""), \
             mock.patch("dispatch_replacement.seal_launch_input", return_value=""), \
             redirect_stdout(stdout):
            args = self.args(Path(self.tmp))
            args.action = action
            return C.append_job(Path(self.tmp) / "jobs.log", args, harness="claude",
                                runtime_sandbox="adapter-default", effort_key="effort",
                                claim=lambda *a, **kw: claimed, marker_gate=None)

    def test_a_started_registration_names_its_row_before_the_launch_goes_on(self):
        """A framed start launches its second leg from this line instead of the whole receipt;
        a refused claim or a registration without a start prints nothing."""
        for action, claimed, expected in (("start", True, "attempt_registered=att-1\n"),
                                          ("start", False, ""), ("register", True, "")):
            with self.subTest(action=action, claimed=claimed):
                out = io.StringIO()
                self.assertEqual(self._append_started(out, action=action, claimed=claimed), claimed)
                self.assertEqual(out.getvalue(), expected)

    def test_a_reader_that_is_gone_does_not_stop_the_registered_launch(self):
        """The line is a notice: a closed pipe or a closed stdout leaves the registered row to be launched."""
        read_end, write_end = os.pipe()
        os.close(read_end)                                   # nobody reads any more: EPIPE on write
        broken = os.fdopen(write_end, "w")
        closed = io.StringIO()
        closed.close()                                       # ValueError on write
        try:
            for stdout in (broken, closed):
                with self.subTest(stdout=type(stdout).__name__):
                    self.assertTrue(self._append_started(stdout))
        finally:
            try:
                broken.close()
            except OSError:
                pass

    def test_repository_marker_is_only_added_for_non_git_rows(self):
        non_git_fields = self.row("codex", repository_kind="non-git",
                                  runtime_sandbox="workspace-write", effort_key="reasoning")
        self.assertEqual(non_git_fields["repository"], "non-git")

    def test_only_the_declared_translation_differs(self):
        rows = {
            "claude": self.row("claude", runtime_sandbox="adapter-default", effort_key="effort",
                               adapter_fields=",permission_mode=bypass"),
            "codex": self.row("codex", runtime_sandbox="workspace-write", effort_key="reasoning",
                              adapter_fields=",approval=never"),
            "opencode": self.row("opencode", runtime_sandbox="adapter-default", effort_key="variant"),
        }
        own = {"harness", "runtime_sandbox", "effort", "reasoning", "variant", "permission_mode",
               "approval", "supervisor_lease_file"}
        common = [{k: v for k, v in fields.items() if k not in own} for fields in rows.values()]
        self.assertEqual(common[0], common[1])
        self.assertEqual(common[0], common[2])
        self.assertEqual(rows["opencode"]["completion_delivery"], "session-resume-supervised")
        self.assertEqual(rows["codex"]["reasoning"], "high")
        self.assertEqual(rows["claude"]["supervisor_lease_nonce"], "nonce")

    def test_launch_records_all_or_no_main_runtime_fields(self):
        from unittest import mock
        with mock.patch.object(C, "_retention_main_identity",
                               return_value=("codex", "431", "900", "pid:[4026531836]")):
            fields = self.row("codex", runtime_sandbox="workspace-write", effort_key="reasoning")
        self.assertNotIn("repository", fields)
        self.assertEqual((fields["main_runtime_harness"], fields["main_runtime_pid"],
                          fields["main_runtime_pid_start"], fields["main_runtime_ns"]),
                         ("codex", "431", "900", "pid:[4026531836]"))
        with mock.patch.object(C, "_retention_main_identity", return_value=None):
            absent = self.row("claude", runtime_sandbox="adapter-default", effort_key="effort")
        self.assertFalse(any(key.startswith("main_runtime_") for key in absent))

    def test_nested_main_runtime_identity_follows_only_exact_parent_attempts(self):
        from types import SimpleNamespace
        from unittest import mock
        jobs = Path(self.tmp) / "jobs.log"
        parent = "att-parent"
        root = "att-root"
        jobs.write_text(
            "2026-01-01T00:00:00Z\tdone\t/repo\t/wt\troot\tattempt_id=att-root,dispatch_depth=1,main_runtime_harness=claude,main_runtime_pid=21,main_runtime_pid_start=32,main_runtime_ns=pid:[1]\n"
            "2026-01-01T00:00:00Z\tdone\t/repo\t/wt\tchild\tattempt_id=att-parent,parent_attempt_id=att-root,dispatch_depth=2\n",
            encoding="utf-8")
        args = SimpleNamespace(dispatch_depth=3, parent_binding=SimpleNamespace(attempt_id=parent))
        with mock.patch.object(C, "_interactive_main_identity", side_effect=AssertionError):
            self.assertEqual(C._retention_main_identity(jobs, args, "opencode"),
                             ("claude", "21", "32", "pid:[1]"))
        jobs.write_text(jobs.read_text().replace("parent_attempt_id=att-root", "parent_attempt_id=att-missing"))
        self.assertIsNone(C._retention_main_identity(jobs, args, "opencode"))

    def test_shared_start_path_checks_projection_before_seal_and_spawn(self):
        from unittest import mock

        args = self.args(Path(self.tmp))
        args.action = "start"
        args.route_file = None
        jobs = Path(self.tmp) / "fenced.jobs.log"
        claimed = []
        with mock.patch.object(C.commit_policy, "assert_launch_permission_projection",
                               side_effect=[None, C.DispatchContractError(
                                   "runtime-permission-projection-changed",
                                   "axis=git_operation predecessor=None candidate=merge child_spawned=0")]) as check, \
             mock.patch.object(C.subprocess, "check_output", return_value="/repo\n"), \
             mock.patch.object(C, "sealed_launch_home", return_value="/home"), \
             mock.patch.object(C, "workflow_completion_receipt", return_value=""), \
             mock.patch.object(C, "stage_session_metadata", return_value=""), \
             mock.patch.object(C, "route_node_leg_fields", return_value=("-", "-")), \
             mock.patch.object(C, "secrets") as secrets_, \
             mock.patch("review_input.registration_fragment", return_value=""), \
             mock.patch("dispatch_replacement.seal_launch_input", return_value=""):
            secrets_.token_hex.return_value = "nonce"
            C.append_job(jobs, args, harness="codex", runtime_sandbox="workspace-write",
                         effort_key="reasoning", claim=lambda *a, **kw: claimed.append(kw) or True,
                         marker_gate=None, replacement_sandbox="workspace-write")
            self.assertEqual(check.call_count, 1)
            with self.assertRaises(C.DispatchContractError) as refused:
                claimed[0]["preclaim"]([])
            self.assertIn("child_spawned=0", refused.exception.detail)
            self.assertEqual(check.call_count, 2)

class LoopbackAdmissionTest(unittest.TestCase):
    """U10: lab and declared loopback still refuse when unsupported, without a manual fallback hint."""

    def route(self, tmp, **node):
        base = {"id": "execute", "completion_gate": "code-execute", "commit_expected": True}
        base.update(node)
        path = Path(tmp) / "route.json"
        path.write_text(json.dumps({"schema_version": 2, "capability": "autopilot-code",
                                    "nodes": [base]}))
        return path

    def args(self, tmp, route):
        return argparse.Namespace(
            route_id="rt-fixture", route_hash="sha256:fixture", route_node="execute",
            registry_digest="fixture", write_scope="source/**", route_file=str(route),
            worktree=tmp, artifact_root=tmp, capability="autopilot-code", intensity="standard",
            unit="dev/backend", action="start", model_role="fast implementer",
            model_profile="balanced", attempt_id=None, jobs=str(Path(tmp) / "jobs.log"),
            agent_home=Path(tmp))

    def test_unsupported_declared_requirement_refuses_with_harness_not_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            route = self.route(tmp, runtime_requirements=["loopback-listen"])
            out = io.StringIO()
            with mock.patch("codex_permission_profile.local_verification_available",
                            return_value=False), redirect_stdout(out):
                code = C.validate_route_record(self.args(tmp, route), marker_gate=lambda *_: None,
                                               runtime_harness="codex",
                                               runtime_sandbox="workspace-write")
            self.assertEqual(code, 69)
            text = out.getvalue()
            self.assertIn("reason=loopback-only-unsupported\n", text)
            self.assertIn("child_spawned=0\n", text)
            self.assertIn("harness=codex\n", text)
            self.assertNotIn("fallback=", text)

    def test_runtime_sandbox_reaches_the_support_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            route = self.route(tmp, runtime_requirements=["loopback-listen"])
            seen = []
            real = C.validate_runtime_requirements
            def capture(record, node, *, supported):
                seen.append(supported)
                return real(record, node, supported=supported)
            result = subprocess.CompletedProcess([], 65, "", '{"status":"blocked","reason":"stop"}\n')
            for sandbox, expected in (("workspace-write", {"loopback-listen"}),
                                      ("danger-full-access", set()), (None, set())):
                with self.subTest(sandbox=sandbox), redirect_stdout(io.StringIO()), \
                     mock.patch("codex_permission_profile.local_verification_available",
                                return_value=True), \
                     mock.patch.object(C, "validate_runtime_requirements", side_effect=capture), \
                     mock.patch.object(C, "validate_route_mode_axes"), \
                     mock.patch.object(C.subprocess, "run", return_value=result):
                    C.validate_route_record(self.args(tmp, route), marker_gate=lambda *_: None,
                                            runtime_harness="codex", runtime_sandbox=sandbox)
                self.assertEqual(seen.pop(), expected)

    def test_approved_stage_is_not_a_new_hard_requirement(self):
        with tempfile.TemporaryDirectory() as tmp:
            route = self.route(tmp)
            result = subprocess.CompletedProcess([], 65, "", '{"status":"blocked","reason":"stop"}\n')
            out = io.StringIO()
            for harness in ("codex", "claude", "opencode"):
                with self.subTest(harness=harness), redirect_stdout(out), \
                     mock.patch("codex_permission_profile.local_verification_available",
                                return_value=False), \
                     mock.patch.object(C, "validate_route_mode_axes"), \
                     mock.patch.object(C.subprocess, "run", return_value=result):
                    code = C.validate_route_record(self.args(tmp, route), marker_gate=lambda *_: None,
                                                   runtime_harness=harness,
                                                   runtime_sandbox="workspace-write")
                self.assertEqual(code, 65)
            self.assertNotIn("loopback-only-unsupported", out.getvalue())


if __name__ == "__main__":
    unittest.main()
