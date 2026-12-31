#!/usr/bin/env python3
"""GPU device policy stays scoped and agrees across probe, tuple and execution."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import gpu_execution_sandbox as G
import execution_access as E
import owner_write_advisory as A
from split_module_fixture import patch_split

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


C = load("gpu_codex", "adapters/codex/bin/dispatch-headless.py")
R = load("gpu_route", "utilities/capability-route.py")
D = load("gpu_node", "utilities/dispatch-node.py")
P = load("gpu_readiness", "utilities/dispatch-readiness.py")
S = load("gpu_supervisor", "utilities/codex-app-server-supervisor.py")


class SandboxFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.worktree = self.root / "worktree"
        self.artifact = self.root / "artifact"
        self.home = self.root / "home"
        self.state = self.root / "state" / "dispatch"
        self.install = self.root / "install"
        self.data = self.root / "approved-data"
        for path in (self.worktree, self.artifact, self.home, self.state, self.install, self.data):
            path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.worktree)], check=True)
        subprocess.run(["git", "-C", str(self.worktree), "config", "user.email",
                        "fixture@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.worktree), "config", "user.name",
                        "Fixture"], check=True)
        (self.worktree / "fixture.txt").write_text("known idle worktree\n")
        subprocess.run(["git", "-C", str(self.worktree), "add", "fixture.txt"], check=True)
        subprocess.run(["git", "-C", str(self.worktree), "commit", "-qm", "fixture"], check=True)
        self.env = {"HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex"),
                    "XDG_CONFIG_HOME": str(self.home / ".config"),
                    "XDG_STATE_HOME": str(self.root / "state")}
        self.env_patch = mock.patch.dict(os.environ, self.env, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.context = E.AccessContext.build(worktree=self.worktree, artifact_root=self.artifact,
            dispatch_state_root=self.state, agent_home=self.install, environ=self.env)
        self.route = {"capability": "autopilot-lab", "owner_dispatch_depth": 1,
                      "effective_intensity": "standard", "cwd": str(self.worktree),
                      "selection": {"promotion_signals": [{"signal": "gpu"}]},
                      "nodes": [{"id": "scaffold", "kind": "pipeline-stage", "resource_class": "normal"},
                                {"id": "full-run", "kind": "resource-runner", "resource_class": "long-running"}]}
        self.route_file = self.root / "route.json"
        self.request_file = self.root / "request.json"

    def args(self, **changes):
        self.route_file.write_text(json.dumps(self.route))
        values = dict(dispatch_depth=1, worker_type="owner", intensity="standard",
                      route_file=str(self.route_file), route_node=None, owner_route_binding=None,
                      sandbox="workspace-write", replacement_input_argv=[],
                      launch_lifecycle="detached", parent_harness="codex", parent_transport="headless",
                      parent_sandbox="danger-full-access", worktree=str(self.worktree),
                      artifact_root=str(self.artifact), agent_home=str(self.install),
                      jobs_path=self.state / "jobs.log", attempt_id="att-gpu", command_attempt_id=None,
                      resolved_completion_delivery="one-shot", report_bundle_root=None, max_continuations=12,
                      route_id=None, nested_headless_network=False, write_scope=None,
                      resolved_model_settings={"source": "inherit", "context_window": "800000"}, approval="never", execution_access_grant=None)
        values.update(changes)
        return argparse.Namespace(**values)

    def request(self, **changes):
        data = {"schema_version": 1, "writable_roots": [str(self.data)], "read_roots": [],
                "network": {"required": False, "reason": "", "hosts": []},
                "enforcement_required": "any", "justification": {str(self.data): "approved data"}}
        data.update(changes)
        self.request_file.write_text(json.dumps(data))
        return E.load_request(self.request_file, context=self.context)


class GpuSandboxTest(SandboxFixture):
    def test_typed_scope_does_not_infer_task_prose_or_change_normal_children(self):
        self.assertEqual(G.select(self.route)["sandbox"], "danger-full-access")
        self.assertFalse(G.select(self.route, owner=False, node="scaffold")["gpu_scope"])
        for cap in ("autopilot-code", "route-frame"):
            route = {**self.route, "capability": cap, "selection": {}}
            self.assertEqual(G.select_fresh(route)["sandbox"], "workspace-write")
        route = {**self.route, "nodes": [self.route["nodes"][0]], "selection": {},
                 "work_request": {"text": "GPU NVIDIA training"}}
        self.assertFalse(G.select(route)["gpu_scope"])
        self.route["nodes"][0]["resource_class"] = "gpu"
        self.assertTrue(G.select(self.route, owner=False, node="scaffold")["gpu_scope"])
        args = self.args(dispatch_depth=2, worker_type="stage", route_node="full-run")
        C.apply_gpu_execution_sandbox(args)
        self.assertEqual(C.effective_runtime_sandbox(args), "danger-full-access")

    def test_signal_free_lab_execution_and_validation_workers_use_gpu_sandbox(self):
        self.route["selection"] = {}
        self.route["nodes"] = [
            {"id": name, "kind": "review-worker", "resource_class": "normal"}
            for name in ("smoke", "run-verify", "plan", "report", "handoff")
        ] + [{"id": "full-run", "kind": "resource-runner", "resource_class": "long-running"},
             {"id": "smoke-alternative", "parallel_anchor": "smoke", "kind": "review-worker"},
             {"id": "frame-gpu", "parallel_anchor": "smoke", "kind": "frame-worker"}]
        choice = G.select(self.route)
        self.assertEqual(choice["gpu_resource_nodes"],
                         ["smoke", "run-verify", "full-run", "smoke-alternative"])
        for node in self.route["nodes"]:
            with self.subTest(node=node["id"]):
                gpu = node["id"] in choice["gpu_resource_nodes"]
                args = self.args(dispatch_depth=2, worker_type="review", route_node=node["id"],
                                 parent_harness="claude", parent_sandbox="adapter-default")
                C.apply_gpu_execution_sandbox(args)
                self.assertEqual(C.effective_runtime_sandbox(args),
                                 "danger-full-access" if gpu else "workspace-write")
                for delivery in ("one-shot", "app-server-supervised"):
                    args.resolved_completion_delivery = delivery
                    self.assertIn("--sandbox " + args.sandbox,
                                  C.shell_command(args, self.root / "prompt", self.root / "log"))
                policy = S.sandbox_policy(argparse.Namespace(sandbox=args.sandbox, network_access=False,
                    worktree=str(self.worktree), writable_root=[]))
                self.assertEqual(policy["type"], "dangerFullAccess" if gpu else "workspaceWrite")

    def test_same_cycle_suffix_keeps_sealed_owner_but_normal_child_default(self):
        choice = G.select(self.route)
        suffix = {**self.route, "continuation_contract_version": 1,
                  "codex_execution_sandbox": choice, "nodes": [self.route["nodes"][0]]}
        self.assertEqual(G.select(suffix), choice)
        self.assertFalse(G.select(suffix, owner=False, node="scaffold")["gpu_scope"])
        self.assertEqual(G.select({**suffix, "capability": "autopilot-code"})["sandbox"], "danger-full-access")
        self.assertEqual(G.select(suffix, requested="read-only")["sandbox"], "read-only")

    def test_catalog_compute_scope_covers_eval_resume_borrowed_and_parallel_parts(self):
        for stage in ("eval-smoke", "eval-run", "resume-run", "smoke", "full-run", "run-verify"):
            route = {"capability": "autopilot-lab", "nodes": [
                {"id": stage, "kind": "resource-runner"}], "selection": {}}
            with self.subTest(stage=stage):
                self.assertEqual(G.fresh_gpu_resource_nodes(route), [stage])
        borrowed = {"capability": "autopilot-code", "selection": {}, "nodes": [
            {"id": "borrowed-smoke", "part": "autopilot-lab:smoke", "kind": "resource-runner"},
            {"id": "borrowed-parallel", "part": "autopilot-lab:smoke",
             "parallel_anchor": "smoke", "kind": "review-worker"},
            {"id": "plain", "part": "autopilot-code:test", "kind": "pipeline-stage"},
            {"id": "frame", "part": "autopilot-lab:smoke", "kind": "frame-worker"},
            {"id": "frame-unit", "part": "autopilot-lab:smoke", "kind": "review-worker",
             "unit": "plan/frame"},
        ]}
        self.assertEqual(G.fresh_gpu_resource_nodes(borrowed), ["borrowed-smoke", "borrowed-parallel"])

    def test_historical_seal_and_tuple_prevent_catalog_reselection(self):
        nodes = [{"id": "old", "part": "autopilot-code:test"},
                 {"id": "new-compute", "part": "autopilot-lab:eval-run"}]
        old = {"capability": "autopilot-code", "nodes": nodes,
               "codex_execution_sandbox": {"sandbox": "workspace-write", "source": "old-seal",
                   "gpu_scope": False, "gpu_resource_nodes": []}}
        self.assertEqual(G.fresh_gpu_resource_nodes(old), ["new-compute"])
        self.assertEqual(G.gpu_resource_nodes(old), [])
        self.assertEqual(G.select(old)["sandbox"], "workspace-write")
        self.assertFalse(G.select(old)["gpu_scope"])
        historical = {"capability": "autopilot-code", "nodes": nodes,
            "dispatch_evidence": {"tuples": [{"parent_harness": "codex",
                "parent_sandbox": "workspace-write"}, {"parent_harness": "codex",
                "parent_sandbox": "danger-full-access"}]}}
        self.assertEqual(G.select(historical)["source"], "default")
        self.assertEqual(G.select(historical)["sandbox"], "workspace-write")
        self.assertFalse(G.select(historical)["gpu_scope"])
        self.assertEqual(G.gpu_resource_nodes(historical), [])

    def test_preseal_eval_route_keeps_owner_sandbox_and_does_not_add_gpu_or_lease(self):
        self.route["nodes"] = [{"id": "eval-run", "part": "autopilot-lab:eval-run",
                                "kind": "resource-runner"}]
        self.route["dispatch_evidence"] = {"tuples": [
            {"parent_harness": "codex", "parent_sandbox": "danger-full-access"},
            {"parent_harness": "codex", "parent_sandbox": "workspace-write"}]}
        args = self.args()
        original_sandbox = args.sandbox
        original = self.route_file.read_bytes()
        C.apply_gpu_execution_sandbox(args)
        self.assertEqual(original_sandbox, args.sandbox)
        self.assertFalse(args.gpu_execution_scope)
        self.assertIsNone(args.gpu_execution_selection)
        self.assertEqual([], G.gpu_resource_nodes(self.route))
        self.assertEqual(original, self.route_file.read_bytes())

    def test_existing_override_precedence_is_shared(self):
        choice = G.select(self.route, requested="read-only", environ={
            "CODEX_DISPATCH_SANDBOX": "danger-full-access", "CODEX_DISPATCH_SANDBOX_FORCE": "workspace-write"})
        self.assertEqual((choice["sandbox"], choice["source"]), ("workspace-write", "forced-env"))
        self.assertEqual(G.select(self.route, requested="read-only", environ={})["sandbox"], "read-only")
        with mock.patch.dict(os.environ, {"CODEX_DISPATCH_SANDBOX_FORCE": "read-only"}):
            args = self.args()
            C.apply_gpu_execution_sandbox(args)
            self.assertEqual(args.sandbox, "read-only")
            self.assertFalse(C.nested_headless_network_enabled(args))
        normal = self.args()
        normal.gpu_execution_scope = False
        normal.sandbox = "danger-full-access"
        self.assertFalse(C.nested_headless_network_enabled(normal))
        readonly_child = self.args(dispatch_depth=2, worker_type="stage", route_node="full-run",
            launch_lifecycle=C.FOREGROUND_SCOPED, parent_sandbox="workspace-write", sandbox="read-only",
            replacement_input_argv=["--sandbox", "read-only"])
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_CHILD": "1"}):
            C.apply_gpu_execution_sandbox(readonly_child)
            self.assertEqual(C.effective_runtime_sandbox(readonly_child), "read-only")

    def evidence(self, choice, owners=("codex",)):
        with mock.patch.object(P.NESTED, "command_check", return_value=("supported", "fixture", "")), \
             mock.patch.object(P.NESTED, "prospective_owner_registry_check", return_value=(True, "")):
            return P.generate(worktree=self.worktree, jobs=self.state / "jobs.log",
                owner_harnesses=list(owners), child_harnesses=["codex"], codex_execution_selection=choice)

    def test_gpu_readiness_sealed_parent_and_actual_exec_app_server_agree(self):
        # BC's actual shape: scaffold remains normal; full-run declares GPU need.
        for env in ({}, {"CODEX_DISPATCH_SANDBOX_FORCE": "workspace-write"}):
            with mock.patch.dict(os.environ, env):
                choice = G.select(self.route)
                evidence = self.evidence(choice)
                row = evidence["tuples"][0]
                self.assertEqual(row["status"], "supported")
                self.assertEqual(row["parent_sandbox"], choice["sandbox"])
                self.route["codex_execution_sandbox"] = choice
                self.route["dispatch_evidence"] = evidence
                node = {"id": "scaffold", "dispatch_depth": 2,
                        "fallback_hops": R._fallback_chain(evidence, expected_worktree=self.worktree, require_scope=True)}
                args = self.args()
                C.apply_gpu_execution_sandbox(args)
                parent = {"parent_harness": "codex", "parent_transport": "headless", "parent_sandbox": args.sandbox}
                D.resolve_checked_tuple(self.route, node, "codex", parent)
                self.assertTrue(C.nested_headless_network_enabled(args))
                args.worker_type = "stage"  # Isolate existing argv builders from owner supervision.
                for delivery in ("one-shot", "app-server-supervised"):
                    args.resolved_completion_delivery = delivery
                    command = C.shell_command(args, self.root / "prompt", self.root / "log")
                    self.assertIn("--sandbox " + choice["sandbox"], command)
                policy = S.sandbox_policy(argparse.Namespace(sandbox=args.sandbox, network_access=True,
                    worktree=str(self.worktree), writable_root=[str(self.data)]))
                self.assertEqual(policy["type"], "dangerFullAccess" if args.sandbox == "danger-full-access" else "workspaceWrite")
            self.route.pop("codex_execution_sandbox")

    def enable_readiness_cli(self):
        # Only the model CLI is fake; selection, readiness, registry probe,
        # pin journal and wrapper admission use their real implementation.
        bindir = self.root / "fake-bin"
        bindir.mkdir(exist_ok=True)
        command = bindir / "claude"
        command.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"loggedIn":true}\'\n')
        command.chmod(0o700)
        patch = mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + "/usr/bin:/bin"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_pin_probe_of_gpu_suffix_keeps_sealed_owner_selection(self):
        self.enable_readiness_cli()
        choice = G.select(self.route)
        suffix = {**self.route, "continuation_contract_version": 1,
                  "codex_execution_sandbox": choice, "nodes": [self.route["nodes"][0]],
                  "dispatch_evidence": {"tuples": [{"parent_harness": "codex",
                      "child_harness": "claude", "parent_sandbox": choice["sandbox"],
                      "parent_transport": "headless", "launch_authority": "conductor",
                      "status": "supported"}]}}
        self.assertEqual(G.fresh_gpu_resource_nodes(suffix), [])
        # Every owner family shares the same readiness entry; only Codex's
        # declared sandbox changes for this sealed GPU owner.
        for parent in ("codex", "claude", "opencode"):
            with self.subTest(parent=parent):
                tuples, candidates = R._pin_change_probe(
                    suffix, self.state / "jobs.log", "owner", parent, "codex")
                self.assertEqual(candidates, [])
                self.assertTrue(tuples)
                self.assertTrue(all(row["status"] == "supported" for row in tuples))
                expected = choice["sandbox"] if parent == "codex" else "adapter-default"
                self.assertTrue(all(row["parent_sandbox"] == expected for row in tuples))
                self.assertTrue(all(row["checked_worktree"] == str(self.worktree) for row in tuples))

    def test_pin_probe_does_not_retroactively_promote_preseal_compute(self):
        self.enable_readiness_cli()
        self.route["nodes"] = [{"id": "eval-run", "kind": "resource-runner"}]
        self.route["dispatch_evidence"] = {"tuples": [{
            "parent_harness": "codex", "child_harness": "claude",
            "parent_sandbox": "workspace-write", "parent_transport": "headless",
            "launch_authority": "conductor", "status": "supported"}]}
        self.assertTrue(G.fresh_gpu_resource_nodes(self.route))
        tuples, _ = R._pin_change_probe(self.route, self.state / "jobs.log", "owner", "codex", "codex")
        self.assertTrue(all(row["status"] == "supported" for row in tuples))
        self.assertTrue(all(row["parent_sandbox"] == "workspace-write" for row in tuples))
        self.assertFalse(G.select(self.route)["gpu_scope"])

    def test_owner_uses_matching_tuple_despite_historical_pin_sandbox(self):
        choice = G.select(self.route)
        evidence = self.evidence(choice)
        self.route.update(route_id="rt-pin-fixture", route_hash="sha256:pin-fixture",
            artifact_root=str(self.artifact), codex_execution_sandbox=choice,
            dispatch_evidence=evidence)
        stale = {**evidence["tuples"][0], "parent_sandbox": "workspace-write"}
        auth = C.route_authority
        auth.record_pin_change(self.route, target="owner", pin={"harness": "codex"},
            by={"harness": "codex", "session_id": "fixture-parent"},
            source="fixture", tuples=[stale], candidates=[])
        before = auth.pin_changes_path(self.route).read_bytes()
        args = self.args()
        sealed = self.route_file.read_bytes()
        C.apply_gpu_execution_sandbox(args)
        self.assertEqual(args.sandbox, choice["sandbox"])
        self.assertTrue(args.gpu_execution_scope)
        self.assertEqual(sealed, self.route_file.read_bytes())
        self.assertEqual(before, auth.pin_changes_path(self.route).read_bytes())
        view = auth.route_in_force(self.route)
        self.assertEqual({r["parent_sandbox"] for r in view["dispatch_evidence"]["tuples"]},
                         {"workspace-write", "danger-full-access"})
        node = {"dispatch_depth": 2, "fallback_hops": R._fallback_chain(
            view["dispatch_evidence"], expected_worktree=self.worktree, require_scope=True)}
        D.resolve_checked_tuple(view, node, "codex", {"parent_harness": "codex",
            "parent_transport": "headless", "parent_sandbox": args.sandbox})

    def test_mismatched_tuple_is_not_rescued_by_unusable_full_access_evidence(self):
        choice = G.select(self.route)
        matching = self.evidence(choice)["tuples"][0]
        mismatch = {**matching, "parent_sandbox": "workspace-write"}
        for change in ({"status": "unsupported"}, {"parent_harness": "claude"},
                       {"parent_transport": "interactive"}, {"launch_authority": "ancestor-broker"},
                       {"checked_worktree": str(self.root / "foreign")}):
            with self.subTest(change=change):
                self.route["codex_execution_sandbox"] = choice
                self.route["dispatch_evidence"] = {"tuples": [mismatch, {**matching, **change}]}
                with self.assertRaises(C.DispatchContractError) as caught:
                    C.apply_gpu_execution_sandbox(self.args())
                self.assertEqual(caught.exception.reason, "dispatch-evidence-parent-runtime-mismatch")

    def test_original_workspace_tuple_full_parent_failure_is_preserved(self):
        choice = {**G.select(self.route), "sandbox": "workspace-write"}
        evidence = self.evidence(choice)
        self.route["dispatch_evidence"] = evidence
        node = {"dispatch_depth": 2, "fallback_hops": R._fallback_chain(evidence, expected_worktree=self.worktree, require_scope=True)}
        with self.assertRaisesRegex(D.DispatchNodeError, "dispatch-evidence-parent-runtime-mismatch"):
            D.resolve_checked_tuple(self.route, node, "codex", {"parent_harness": "codex",
                "parent_transport": "headless", "parent_sandbox": "danger-full-access"})
        self.route["codex_execution_sandbox"] = G.select_fresh(self.route)
        args = self.args(sandbox="danger-full-access",
                         replacement_input_argv=["--sandbox", "danger-full-access"])
        with self.assertRaises(C.DispatchContractError) as raised:
            C.apply_gpu_execution_sandbox(args)
        self.assertEqual(raised.exception.reason, "dispatch-evidence-parent-runtime-mismatch")

    def test_normal_compose_seals_the_same_gpu_choice_used_by_readiness(self):
        observed = []
        def readiness(cwd, jobs, parent, children, *, gpu_route=None, owner_harnesses=None):
            choice = G.select(gpu_route)
            observed.append(choice)
            self.assertEqual(owner_harnesses, ("claude", "codex", "opencode"))
            return self.evidence(choice)
        with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}), \
             patch_split(R, "_compose_readiness", side_effect=readiness):
            route = R.compose_route(capability="autopilot-lab", capability_mode="setup",
                shape="staged", graph=None, slug="gpu-fixture", cwd=str(self.worktree),
                artifact_root=str(self.artifact), signals=[], spec_read="fixture",
                campaign_key="gpu-fixture", parent_harness="codex", children=["codex"], jobs=self.state / "jobs.log")
        self.assertEqual(len(observed), 1)
        self.assertEqual(route["codex_execution_sandbox"], observed[0])
        self.assertEqual(route["dispatch_evidence"]["tuples"][0]["parent_sandbox"], "danger-full-access")
        with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}):
            R.verify_route(route, self.worktree)
        self.route = route
        args = self.args()
        C.apply_gpu_execution_sandbox(args)
        self.assertEqual(args.sandbox, "danger-full-access")

    def test_a_one_shot_experiment_owner_gets_the_gpu_and_other_one_shot_owners_do_not(self):
        headless = {"candidates": [{"harness": harness, "transport": "headless", "surface": "registered-headless",
                                    "status": "supported", "probe_source": "fixture",
                                    "probe_time": "2026-12-31T00:00:00Z"} for harness in ("codex", "claude")]}
        for capability, mode, sandbox in (("autopilot-lab", "eval", "danger-full-access"),
                                          ("autopilot-lab", "setup", "danger-full-access"),
                                          ("autopilot-code", "dev", "workspace-write"),
                                          ("autopilot-draft", None, "workspace-write")):
            with self.subTest(capability=capability, mode=mode), \
                 mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}):
                route = self.compose_with_evidence(None, capability=capability, capability_mode=mode,
                                                   shape="solo", intensity="quick", signals=[],
                                                   registered_headless_evidence=headless)
                R.verify_route(route, self.worktree)
                self.assertEqual(route["execution_topology"], "one-shot-owner")
                self.route = route
                args = self.args(intensity="quick")
                C.apply_gpu_execution_sandbox(args)
                self.assertEqual(args.sandbox, sandbox)
                rows = [row for row in A.advisories(route, owner_harness="codex") if row["code"] == G.RECEIPT_CODE]
                self.assertEqual(len(rows), sandbox == "danger-full-access")
                self.assertEqual(G.gpu_resource_nodes(route), [])       # the lease rules stay as they were
                # The same route from before this was sealed keeps what it started with.
                self.route = {key: value for key, value in route.items() if key != "codex_execution_sandbox"}
                args = self.args(intensity="quick")
                C.apply_gpu_execution_sandbox(args)
                self.assertEqual(args.sandbox, "workspace-write")

    def test_compose_borrowed_and_extra_compute_parts_match_readiness_seal_and_launch(self):
        cases = [
            ("plan,execute,test,autopilot-lab:smoke,report", None, "autopilot-lab:smoke"),
            ("plan,execute,test,report", [{"id": "gpu-check", "unit": "qa/ml-debug",
                "after": "test", "verify": "read-only GPU query"}], "autopilot-lab:smoke"),
        ]
        for index, (graph, extra_stages, origin) in enumerate(cases):
            observed = []
            def readiness(cwd, jobs, parent, children, *, gpu_route=None, owner_harnesses=None):
                choice = G.select_fresh(gpu_route)
                observed.append(choice)
                return self.evidence(choice)
            with self.subTest(graph=graph), mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}), \
                 patch_split(R, "_compose_readiness", side_effect=readiness):
                route = R.compose_route(capability="autopilot-code", capability_mode="dev",
                    shape="staged", graph=graph, slug=f"gpu-borrowed-{index}", cwd=str(self.worktree),
                    artifact_root=str(self.artifact), signals=[], spec_read="fixture",
                    campaign_key=f"gpu-borrowed-{index}", parent_harness="codex", children=["codex"],
                    jobs=self.state / "jobs.log", extra_stages=extra_stages)
            self.assertEqual(len(observed), 1)
            target = next(item for item in route["nodes"] if item["id"] in observed[0]["gpu_resource_nodes"])
            self.assertEqual(origin, target.get("part"))
            self.assertEqual(observed[0], route["codex_execution_sandbox"])
            self.assertEqual("danger-full-access", route["dispatch_evidence"]["tuples"][0]["parent_sandbox"])
            with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}):
                R.verify_route(route, self.worktree)
            self.route = route
            args = self.args()
            C.apply_gpu_execution_sandbox(args)
            self.assertEqual("danger-full-access", args.sandbox)

    def test_parallel_catalog_compute_leg_matches_readiness_seal_and_launch(self):
        observed = []
        def readiness(cwd, jobs, parent, children, *, gpu_route=None, owner_harnesses=None):
            choice = G.select_fresh(gpu_route)
            observed.append(choice)
            return self.evidence(choice)
        with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}), \
             patch_split(R, "_compose_readiness", side_effect=readiness):
            route = R.compose_route(capability="autopilot-lab", capability_mode="setup",
                shape="staged", graph=None, slug="gpu-parallel", cwd=str(self.worktree),
                artifact_root=str(self.artifact), intensity="strong", signals=[], spec_read="fixture",
                campaign_key="gpu-parallel", parent_harness="codex", children=["codex"],
                jobs=self.state / "jobs.log")
        self.assertEqual(len(observed), 1)
        parallel = next(node for node in route["nodes"] if node.get("parallel_anchor") == "smoke"
                        and node["id"] != "smoke")
        self.assertIn(parallel["id"], observed[0]["gpu_resource_nodes"])
        self.assertEqual(observed[0], route["codex_execution_sandbox"])
        with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}):
            R.verify_route(route, self.worktree)
        self.route = route
        args = self.args(dispatch_depth=2, worker_type="review", route_node=parallel["id"])
        C.apply_gpu_execution_sandbox(args)
        self.assertEqual("danger-full-access", args.sandbox)

    def compose_with_evidence(self, evidence, **changes):
        values = dict(capability="autopilot-lab", capability_mode="setup", shape="staged",
            graph=None, slug="gpu-frame-fixture", cwd=str(self.worktree),
            artifact_root=str(self.artifact), signals=["gpu"], spec_read="fixture",
            unassigned=True, parent_harness="codex", children=["codex"],
            jobs=self.state / "jobs.log", dispatch_evidence=evidence)
        values.update(changes)
        return R.compose_route(**values)

    def test_gpu_leg_checks_new_codex_choice_without_relabeling_frame_evidence(self):
        previous = self.evidence({**G.select(self.route), "sandbox": "workspace-write"},
                                 owners=("codex", "claude"))
        original = copy.deepcopy(previous)
        observed = []
        def readiness(cwd, jobs, parent, children, *, gpu_route=None):
            self.assertEqual((parent, children), ("codex", ["codex"]))
            choice = G.select(gpu_route)
            observed.append(choice)
            return self.evidence(choice)
        with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}), \
             patch_split(R, "_compose_readiness", side_effect=readiness):
            route = self.compose_with_evidence(previous)
            R.verify_route(route, self.worktree)
        self.assertEqual(previous, original)
        self.assertEqual(len(observed), 1)
        self.assertEqual(route["codex_execution_sandbox"], observed[0])
        rows = route["dispatch_evidence"]["tuples"]
        self.assertEqual(next(r for r in rows if r["parent_harness"] == "codex")["parent_sandbox"],
                         "danger-full-access")
        self.assertEqual(next(r for r in rows if r["parent_harness"] == "claude"),
                         next(r for r in R._validate_dispatch_evidence(original)["tuples"]
                              if r["parent_harness"] == "claude"))

    def test_normal_and_other_parent_frame_evidence_is_reused(self):
        for owners, changes in ((("claude",), {}), (("codex",), {
                "capability": "autopilot-code", "capability_mode": "dev",
                "graph": "execute,test,report", "signals": []})):
            with self.subTest(owners=owners, changes=changes):
                evidence = self.evidence({**G.select(self.route), "sandbox": "workspace-write"}, owners=owners)
                original = copy.deepcopy(evidence)
                probe = {**evidence, "candidates": []}
                supplied = R._leg_evidence({"shape": "staged", "capability": changes.get("capability", "autopilot-lab")},
                                           lambda: probe)
                self.assertEqual(supplied["dispatch_evidence"]["tuples"], original["tuples"])
                with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}), \
                     patch_split(R, "_compose_readiness") as readiness:
                    route = self.compose_with_evidence(supplied["dispatch_evidence"], **changes)
                    R.verify_route(route, self.worktree)
                readiness.assert_not_called()
                self.assertEqual(route["dispatch_evidence"]["tuples"],
                                 R._validate_dispatch_evidence(original)["tuples"])
                self.assertEqual(evidence, original)

    def test_gpu_choice_does_not_replace_foreign_or_failed_scope_evidence(self):
        for reason in ("foreign", "exact-worktree"):
            evidence = self.evidence({**G.select(self.route), "sandbox": "workspace-write"})
            row = evidence["tuples"][0]
            if reason == "foreign":
                row["checked_worktree"] = str(self.data)
                expected = "dispatch-evidence-worktree-mismatch"
            else:
                row.update(status="unsupported", failure_scope="exact-worktree",
                           retry_on_isolated_worktree=1, codex_command="ok")
                expected = "dispatch-evidence-exact-worktree-reprobe-required"
            original = copy.deepcopy(evidence)
            with self.subTest(reason=reason), mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}), \
                 patch_split(R, "_compose_readiness") as readiness:
                with self.assertRaisesRegex(ValueError, expected):
                    self.compose_with_evidence(evidence)
                readiness.assert_not_called()
                self.assertEqual(evidence, original)

    def test_scoped_any_grant_is_logical_and_canonical_record_is_honest(self):
        request = self.request(network={"required": True, "reason": "approved transfer", "hosts": ["fixture.invalid:22"]})
        grant = E.build_grant(request, runtime="codex-exec", effective_sandbox="danger-full-access",
                              gpu_resource_scope=True, network_available=True)
        self.assertEqual((grant.file_enforcement, grant.network_enforcement), ("none", "none"))
        self.assertEqual(grant.network, "granted-unenforced")
        self.assertIn("file-enforcement-none", grant.unmet)
        self.assertIn("network-enforcement-none", grant.unmet)
        path, _ = E.publish_effective_grant(jobs=self.state / "jobs.log", attempt_id="att-gpu",
            route_id="rt-gpu", route_hash="sha256:" + "a" * 64, runtime="codex-exec",
            sandbox="danger-full-access", grant=grant, default_writable_roots=[self.worktree], network_allowed=True)
        record = json.loads(path.read_text())
        self.assertEqual(record["boundary"], "logical-request")
        self.assertFalse(record["os_filesystem_enforced"])
        self.assertFalse(record["os_network_enforced"])
        self.assertEqual(record["unmet"], list(grant.unmet))

    def test_implicit_inventory_request_is_any_and_explicit_strict_stays_strict(self):
        inventory = self.root / "compute-hosts.yaml"
        run_root = self.root / "inventory-runs"
        inventory.write_text(f"schema_version: 1\nrun_root: {run_root}\nhosts:\n  fixture:\n    ssh_host: local\n")
        route = {**self.route, "route_id": "rt-implicit", "route_hash": "sha256:" + "a" * 64,
                 "artifact_root": str(self.artifact), "work_request": {"text": "Read-only GPU query"}}
        with mock.patch.dict(os.environ, {"COMPUTE_HOSTS_CONFIG": str(inventory)}):
            prepared = E.prepare_task_request(route, self.state / "jobs.log")
            request = E.load_request(prepared, context=self.context)
            self.assertEqual(request.enforcement_required, "any")
            self.assertEqual(request.writable_roots, (run_root,))
            self.assertTrue(request.network_required)
            self.assertEqual(request.read_roots, ())  # inventory's parent holds the worktree: never grant that tree
            grant = E.build_grant(request, runtime="codex-exec", effective_sandbox="danger-full-access",
                                  gpu_resource_scope=True, network_available=True)
            self.assertEqual(grant.file_enforcement, "none")
            self.request(enforcement_required="os-sandbox")
            original = self.request_file.read_bytes()
            route = {**route, "route_id": "rt-explicit", "route_hash": "sha256:" + "b" * 64}
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_EXECUTION_ACCESS_FILE": str(self.request_file)}):
                prepared = E.prepare_task_request(route, self.state / "jobs.log")
            strict = E.load_request(prepared, context=self.context)
            self.assertEqual(strict.enforcement_required, "os-sandbox")
            self.assertEqual(self.request_file.read_bytes(), original)
            with self.assertRaises(E.ExecutionAccessError):
                E.build_grant(strict, runtime="codex-exec", effective_sandbox="danger-full-access", gpu_resource_scope=True)
        self.assertFalse(run_root.exists())

    def test_strict_readonly_general_full_and_parent_outside_still_refuse(self):
        for sandbox, scoped, enforcement in (("danger-full-access", True, "os-sandbox"),
                ("read-only", True, "any"), ("danger-full-access", False, "any")):
            with self.assertRaises(E.ExecutionAccessError):
                E.build_grant(self.request(enforcement_required=enforcement), runtime="codex-exec",
                              effective_sandbox=sandbox, gpu_resource_scope=scoped)
        request = self.request()
        with self.assertRaisesRegex(E.ExecutionAccessError, "execution-access-exceeds-parent"):
            E.bind_request(str(self.request_file), environ=self.env, context=self.context,
                is_child=True, parent=E.ParentGrant(writable_roots=(self.worktree,)), runtime="codex-exec",
                effective_sandbox="danger-full-access", gpu_resource_scope=True)
        request = self.request(network={"required": True, "reason": "approved transfer", "hosts": []})
        with self.assertRaisesRegex(E.ExecutionAccessError, "execution-access-exceeds-parent:network"):
            E.assert_within_parent(request, E.ParentGrant(writable_roots=(self.data,), network_allowed=False), is_child=True)

    def test_compose_and_applied_receipts_disclose_enforcement(self):
        self.route["work_request"] = {"owner_harness": "codex"}
        for applied in (False, True):
            rows = A.advisories(self.route, owner_harness="codex",
                sandbox="danger-full-access" if applied else None, gpu_selection=G.select(self.route))
            row = next(r for r in rows if r["code"] == G.RECEIPT_CODE)
            self.assertIn("OS enforcement가 없습니다", row["message"])
            self.assertEqual(row["file_enforcement"], "none")
            self.assertEqual(A.receipt_advisories(A.RECEIPT_KEY + json.dumps(row)), [row])


class HostPayloadSandboxTest(SandboxFixture):
    """A typed GPU-free host resource lifts only its own payload; owners and models stay put."""

    def host_node(self, **changes):
        node = {"id": "autopilot-lab-host-run", "part": "autopilot-lab:host-run", "kind": "resource-runner",
                "resource_class": "long-running", "resource_transport": "detached-process",
                "continuation": {"kind": "supervised"}}
        node.update(changes)
        return node

    def host_route(self, **changes):
        route = {"capability": "autopilot-code", "owner_dispatch_depth": 1, "cwd": str(self.worktree),
                 "artifact_root": str(self.artifact), "selection": {},
                 "nodes": [{"id": "execute", "kind": "pipeline-stage", "resource_class": "normal"},
                           self.host_node(),
                           {"id": "test", "kind": "review-worker", "resource_class": "normal"}]}
        route.update(changes)
        return route

    def test_typed_host_part_selects_only_its_payload(self):
        route = self.host_route()
        self.assertEqual(G.fresh_host_payload_nodes(route), ["autopilot-lab-host-run"])
        self.assertEqual(G.fresh_gpu_resource_nodes(route), [])
        for kwargs in ({}, {"owner": False, "node": "execute"}, {"owner": False, "node": "autopilot-lab-host-run"}):
            choice = G.select_fresh(route, **kwargs)
            self.assertEqual((choice["sandbox"], choice["gpu_scope"], choice["gpu_resource_nodes"]),
                             ("workspace-write", False, []), kwargs)
            self.assertEqual(choice["host_process_payload_nodes"], ["autopilot-lab-host-run"])
        payload = G.select_payload(route, node="autopilot-lab-host-run", environ={})
        self.assertEqual((payload["sandbox"], payload["enforcement"], payload["source"]),
                         ("danger-full-access", "none", "host-process-payload"))
        self.assertIsNone(G.select_payload(route, node="execute", environ={}))
        self.assertIsNone(G.select_payload(route, node=None, environ={}))

    def test_only_a_registered_detached_supervised_resource_qualifies(self):
        cases = {
            "name only": self.host_node(part=None, id="host-run"),
            "unregistered part": self.host_node(part="autopilot-code:host-run"),
            "inline continuation": self.host_node(continuation={"kind": "inline-next"}),
            "not detached": self.host_node(resource_transport="inline"),
            "not a resource": self.host_node(kind="pipeline-stage"),
            "frame": self.host_node(kind="frame-worker"),
            "plan frame unit": self.host_node(unit="plan/frame"),
            "self declared": self.host_node(part="autopilot-lab:diagnose", execution_needs=["host-process"]),
        }
        for label, node in cases.items():
            node = {key: value for key, value in node.items() if value is not None}
            route = self.host_route(nodes=[node])
            self.assertEqual(G.fresh_host_payload_nodes(route), [], label)
            self.assertIsNone(G.select_payload(route, node=node["id"], environ={}), label)

    def test_gpu_signal_and_compute_parts_never_become_host_payload(self):
        route = self.host_route(selection={"promotion_signals": [{"signal": "gpu"}]})
        self.assertEqual(G.fresh_gpu_resource_nodes(route), [])
        self.assertEqual(G.select_fresh(route)["sandbox"], "workspace-write")
        # A mixed graph keeps the compute part's own GPU choice and a separate host set.
        mixed = self.host_route(nodes=[
            self.host_node(),
            {"id": "autopilot-lab-smoke", "part": "autopilot-lab:smoke", "kind": "review-worker"},
            {"id": "autopilot-lab-full-run", "part": "autopilot-lab:full-run", "kind": "resource-runner",
             "resource_class": "long-running", "resource_transport": "detached-process",
             "continuation": {"kind": "supervised"}}])
        choice = G.select_fresh(mixed)
        self.assertEqual((choice["sandbox"], choice["gpu_scope"]), ("danger-full-access", True))
        self.assertEqual(choice["gpu_resource_nodes"], ["autopilot-lab-smoke", "autopilot-lab-full-run"])
        self.assertEqual(choice["host_process_payload_nodes"], ["autopilot-lab-host-run"])
        self.assertFalse(G.select_fresh(mixed, owner=False, node="autopilot-lab-host-run")["gpu_scope"])
        mixed["codex_execution_sandbox"] = choice
        self.assertEqual(G.gpu_resource_nodes(mixed), ["autopilot-lab-smoke", "autopilot-lab-full-run"])
        self.assertEqual(G.host_payload_nodes(mixed), ["autopilot-lab-host-run"])

    def test_a_seal_is_read_as_written_and_never_backfilled(self):
        route = self.host_route()
        sealed = G.select_fresh(route)
        route["codex_execution_sandbox"] = sealed
        self.assertEqual(G.host_payload_nodes(route), ["autopilot-lab-host-run"])
        old = {key: value for key, value in sealed.items() if key != "host_process_payload_nodes"}
        route["codex_execution_sandbox"] = old
        self.assertEqual(G.host_payload_nodes(route), [])
        self.assertIsNone(G.select_payload(route, node="autopilot-lab-host-run", environ={}))
        route["codex_execution_sandbox"] = {**sealed, "host_process_payload_nodes": ["removed-prefix-node"]}
        self.assertEqual(G.host_payload_nodes(route), [])
        self.assertIsNone(G.select_payload(route, node="removed-prefix-node", environ={}))
        # A historical GPU route keeps its owner choice and gains no host payload target.
        historical = {**self.route, "codex_execution_sandbox": {
            "sandbox": "danger-full-access", "source": "gpu-compute-resource", "gpu_scope": True,
            "gpu_resource_nodes": ["full-run"]}}
        self.assertEqual(G.host_payload_nodes(historical), [])
        self.assertEqual(G.select(historical)["sandbox"], "danger-full-access")
        self.assertEqual(G.select(historical)["host_process_payload_nodes"], [])
        # A checked-Codex pre-seal route keeps its GPU judgment (none) and ordinary owner choice.
        legacy = {**self.route, "dispatch_evidence": {"tuples": [{"parent_harness": "codex"}]}}
        self.assertEqual(G.gpu_resource_nodes(legacy), [])
        self.assertEqual(G.select(legacy)["sandbox"], "workspace-write")

    def test_caller_and_forced_selection_keep_the_payload_inside_the_sandbox(self):
        route = self.host_route()
        node = "autopilot-lab-host-run"
        choice = lambda **kw: G.select_payload(route, node=node, **kw)
        self.assertEqual(choice(environ={"CODEX_DISPATCH_SANDBOX": "workspace-write"})["sandbox"], "workspace-write")
        self.assertEqual(choice(environ={}, requested="read-only")["source"], "caller-cli")
        forced = choice(environ={"CODEX_DISPATCH_SANDBOX_FORCE": "workspace-write"}, requested="danger-full-access")
        self.assertEqual((forced["sandbox"], forced["source"], forced["enforcement"]),
                         ("workspace-write", "forced-env", "os-sandbox"))
        route["codex_execution_sandbox"] = G.select_fresh(
            route, requested="workspace-write", environ={})
        self.assertEqual(route["codex_execution_sandbox"]["source"], "caller-cli")
        sealed = choice(environ={})
        self.assertEqual((sealed["sandbox"], sealed["source"]), ("workspace-write", "caller-cli"))
        with self.assertRaisesRegex(ValueError, "invalid-forced-dispatch-sandbox"):
            choice(environ={"CODEX_DISPATCH_SANDBOX_FORCE": "nope"})

    def test_strict_enforcement_request_refuses_host_payload_without_new_input(self):
        route = self.host_route()
        node = "autopilot-lab-host-run"
        jobs = self.state / "jobs.log"
        env = lambda: {**self.env, "AGENT_DISPATCH_EXECUTION_ACCESS_FILE": str(self.request_file)}
        G.assert_host_payload_access(route, node, jobs=jobs, environ=self.env)  # no request: nothing asked
        self.request()
        G.assert_host_payload_access(route, node, jobs=jobs, environ=env())  # `any`: recorded, not refused
        self.request(enforcement_required="os-sandbox")
        with self.assertRaises(E.ExecutionAccessError) as raised:
            G.assert_host_payload_access(route, node, jobs=jobs, environ=env())
        self.assertEqual(raised.exception.reason,
                         "execution-access-enforcement-unavailable:host-process-payload")
        G.assert_host_payload_access(route, "execute", jobs=jobs, environ=env())  # a non-host node is untouched
        # A caller-selected sandbox really enforces, so the strict request is then satisfiable.
        G.assert_host_payload_access(route, node, jobs=jobs, environ={
            **env(), "CODEX_DISPATCH_SANDBOX": "workspace-write"})


if __name__ == "__main__":
    unittest.main()
