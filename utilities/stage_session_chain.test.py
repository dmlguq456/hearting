#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import stage_session_contract as SSC  # noqa: E402

PATH = Path(__file__).with_name("stage-session-chain.py")
SPEC = importlib.util.spec_from_file_location("stage_session_chain", PATH)
CHAIN = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(CHAIN)


class StageSessionChainLaunchPhaseTest(unittest.TestCase):
    def test_actions_forward_exact_launch_phase_before_any_mutation(self):
        expected = {
            "check": "dry-run",
            "register": "register",
            "start": "start",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            route_path = base / "route.json"
            route_path.write_text(json.dumps({"nodes": [{"id": "execute"}]}))
            envelope = base / "chain.json"
            envelope.write_text(json.dumps({
                "route_file": str(route_path), "route_node": "execute"
            }))
            manifest = {
                "route_file": str(route_path), "route_node": "execute",
                "worktree": str(base), "chain_id": "chain-fixture",
                "mode": "parallel", "sessions": [],
            }
            for action, launch_phase in expected.items():
                with self.subTest(action=action), \
                     mock.patch.object(CHAIN, "load_manifest", return_value=manifest), \
                     mock.patch.object(
                         CHAIN.subprocess, "run", return_value=mock.Mock(returncode=64)
                     ) as verify, \
                     mock.patch.object(CHAIN, "resolve_global_registry") as registry, \
                     mock.patch.object(CHAIN, "_run_parallel_subdivision") as dispatch, \
                     mock.patch.object(sys, "argv", [
                         "stage-session-chain.py", action,
                         "--manifest", str(envelope), "--parent", "owner",
                     ]):
                    result = CHAIN.main()
                self.assertEqual(result, 64)
                command = verify.call_args.args[0]
                self.assertEqual(
                    command[command.index("--launch-phase") + 1], launch_phase
                )
                registry.assert_not_called()
                dispatch.assert_not_called()


class StageSessionChainStartTest(unittest.TestCase):
    def test_phase_execution_is_not_replaced_by_verification_for_any_adapter(self):
        # LIVE Codex children treated "Run only: <verify>" as a prohibition
        # on producing the file assigned by the phase brief.
        session = {
            "subsession_id": "ss-live", "index": 1, "count": 2,
            "slug": "live", "phase_brief": "/work/phase.md",
            "narrow_verify": "python3 check.py /work/result.json",
            "expected_round_trips": 1, "attempt_id": "att-live",
            "fixed_files": ["/work/result.json"],
        }
        manifest = {
            "route_file": "/route.json", "route_node": "execute",
            "chain_id": "ssc-live", "mode": "parallel", "worktree": "/work",
        }
        for adapter in ("claude", "codex", "opencode"):
            with self.subTest(adapter=adapter):
                command = CHAIN.SUBDIVISION_ADMISSION.dispatch_command(
                    manifest, {**session, "adapter": adapter}, "start", "owner", Path("/jobs.log"),
                )
                prompt = command[command.index("--prompt-text") + 1]
                self.assertIn("Execute sub-session ss-live from phase brief /work/phase.md", prompt)
                self.assertIn("within the fixed files. Run the required narrow verify:", prompt)
                self.assertIn("Also run any additional checks required by the phase brief.", prompt)
                self.assertNotIn("Run only:", prompt)
                for flag, expected in (("--phase-brief", session["phase_brief"]),
                                       ("--narrow-verify", session["narrow_verify"]),
                                       ("--fixed-file", session["fixed_files"][0]),
                                       ("--stage-authority", "0")):
                    self.assertEqual(command[command.index(flag) + 1], expected)
                self.assertNotIn("--report-path", command)

    def _one_session_retry(self, base: Path, action: str, *, failing: str = ""):
        (base / "route.json").write_text(json.dumps({"nodes": [{"id": "execute"}]}))
        envelope = {"mode": "serial", "route_file": str(base / "route.json"),
                    "route_node": "execute", "sessions": [{}]}
        (base / "gap.json").write_text(json.dumps(envelope))
        manifest = {**envelope, "worktree": str(base), "chain_id": "ssc-gap-fixture",
                    "_manifest_sha256": "deadbeef", "sessions": [{
                        "subsession_id": "ss-gap", "index": 1, "count": 1, "adapter": "claude",
                        "slug": "gap", "phase_brief": "brief", "narrow_verify": "true",
                        "expected_round_trips": 1, "attempt_id": "att-gap", "fixed_files": ["/work/a.py"],
                        "subsession_purpose": "gap-retry"}]}
        launched = []

        def run(command, **_kwargs):
            if "--action" not in command:
                return mock.Mock(returncode=0)  # the route verification
            launched.append(command)
            step = command[command.index("--action") + 1]
            return mock.Mock(returncode=64 if step == failing else 0, stdout="reason=fixture\n", stderr="")

        with mock.patch.object(CHAIN, "load_manifest", return_value=manifest), \
                mock.patch.object(CHAIN.subprocess, "run", side_effect=run), \
                mock.patch.object(CHAIN, "resolve_global_registry",
                                  return_value=mock.Mock(path=str(base / "jobs.log"))), \
                mock.patch("sys.stderr", new_callable=io.StringIO), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch.object(sys, "argv", ["stage-session-chain.py", action,
                                                "--manifest", str(base / "gap.json"), "--parent", "owner"]):
            return CHAIN.main(), launched, out.getvalue()

    def test_retry_of_one_failed_slice_registers_seals_and_starts_one_session(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            result, launched, printed = self._one_session_retry(base, "start")
            self.assertEqual(result, 0)
            self.assertEqual([command[command.index("--action") + 1] for command in launched],
                             ["register", "start"])
            for command in launched:
                self.assertEqual(command[command.index("--subsession-mode") + 1], "serial")
                self.assertEqual(command[command.index("--subsession-purpose") + 1], "gap-retry")
            self.assertTrue((base / "session_chains" / "ssc-gap-fixture.json").is_file())
            self.assertEqual(printed.splitlines(), [
                "chain_id=ssc-gap-fixture", "chain_manifest_sha256=deadbeef", "registered_sessions=1",
                "registered=1", "started=1", "started_subsession_index=1", "child_spawned=1",
                "runtime_wait=registered-children",
            ])

    def test_refused_one_session_retry_never_reports_a_child(self):
        for failing, expected, steps in (("register", 65, 1), ("start", 64, 2)):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as temp_dir:
                result, launched, printed = self._one_session_retry(Path(temp_dir), "start", failing=failing)
                self.assertEqual((result, len(launched)), (expected, steps))
                self.assertNotIn("child_spawned=1", printed)

    def test_retired_serial_commands_return_the_existing_single_session_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            manifest = base / "chain.json"
            manifest.write_text(json.dumps({
                "mode": "serial", "route_file": str(base / "route.json"), "route_node": "execute",
                "sessions": [{}, {}],
            }))
            for action in ("check", "register", "start", "census"):
                with self.subTest(action=action), \
                     mock.patch.object(CHAIN, "resolve_global_registry") as registry, \
                     mock.patch.object(CHAIN.subprocess, "run") as verify, \
                     mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                     mock.patch.object(sys, "argv", ["stage-session-chain.py", action,
                                                   "--manifest", str(manifest), "--parent", "owner"]):
                    self.assertEqual(CHAIN.main(), 65)
                self.assertIn("fallback=single-session-required", out.getvalue())
                self.assertIn("run the stage as one session:", out.getvalue())
                self.assertIn("registered=0\nstarted=0\nchild_spawned=0", out.getvalue())
                registry.assert_not_called()
                verify.assert_not_called()


class PlanSlicesTest(unittest.TestCase):
    """SD-103 cheap path: one command turns the plan's slice list into a proven
    parallel manifest, or a typed refusal."""

    def _fixture(self, td, *, overlap=False, min_intensity="standard"):
        import subprocess
        root = Path(td)
        worktree = root / "wt"
        worktree.mkdir()
        subprocess.run(["git", "init", "-q", str(worktree)], check=True)
        (worktree / "source").mkdir()
        route = {
            "route_id": "rt-plan", "route_hash": "sha256:" + "3" * 64, "cwd": str(worktree),
            "effective_intensity": "standard",
            "nodes": [{
                "id": "execute", "dispatch_depth": 2, "completion_gate": "code-execute",
                "kind": "pipeline-stage", "write_scope": ["source/**", "dev_logs/**"],
                "subdivision": {"min_intensity": min_intensity, "max_slices": 4, "disjointness": "exact-fixed-files"},
            }],
        }
        route_path = root / "route.json"
        route_path.write_text(json.dumps(route), encoding="utf-8")
        second = "source/a.py" if overlap else "source/b.py"
        slices = [
            {"id": "model", "fixed_files": ["source/a.py"], "brief": "change the model", "narrow_verify": "python -m unittest a"},
            {"id": "engine", "fixed_files": [second, "source/c.py"], "brief": "change the engine", "narrow_verify": "python -m unittest b", "expected_round_trips": 3, "adapter": "codex"},
        ]
        slices_path = root / "slices.json"
        slices_path.write_text(json.dumps(slices), encoding="utf-8")
        return route_path, worktree, slices_path, root / "out" / "chain.json"

    @staticmethod
    def _private_defaults(root, *, enabled=("claude", "codex", "opencode"), version=4):
        config = Path(root) / "dispatch-defaults.yaml"
        harnesses = ", ".join(enabled)
        config.write_text(
            f"schema_version: {version}\nharnesses:\n  enabled: [{harnesses}]\nprofiles:\n"
            + "".join(
                f"  {profile}:\n    primary: [{harnesses}]\n    relief: []\n"
                "    last_resort: []\n    promote_relief_below: 0\n"
                for profile in ("deep", "balanced-deep", "balanced", "light", "mini")
            ) + "allocation:\n  strategy: balanced\n  window: 30\ncapabilities:\n",
            encoding="utf-8",
        )
        return config

    @staticmethod
    def _seal_checked_tuples(route_path, harnesses=("claude", "codex")):
        """Seal checked evidence for `harnesses` into the route, as a depth-2 node needs to launch one."""
        row = lambda harness: {
            "child_harness": harness, "checked_worktree": "/tmp/x", "codex_command": "ok" if harness == "codex" else "not-applicable",
            "failure_class": "", "failure_scope": "none", "launch_authority": "conductor", "parent_harness": "claude",
            "parent_sandbox": "default", "parent_transport": "headless", "probe_source": "fixture-check",
            "probe_time": "2026-07-17T00:00:00Z", "status": "supported", "retry_on_isolated_worktree": 0}
        route = json.loads(route_path.read_text())
        route["dispatch_evidence"] = {"tuples": [row(h) for h in harnesses]}
        route["nodes"][0]["fallback_hops"] = [
            {"ordinal": 1, "fallback_hop": "same-harness-headless", "candidates": [row("claude")]},
            {"ordinal": 2, "fallback_hop": "cross-harness-headless",
             "candidates": [row(h) for h in harnesses if h != "claude"]}]
        route_path.write_text(json.dumps(route), encoding="utf-8")

    def test_plan_slices_writes_a_proven_manifest_and_briefs(self):
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            receipt = CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree,
                                        slices_path=slices_path, output_path=output)
            self.assertEqual(receipt["planned"], "ok"); self.assertEqual(receipt["sessions"], 2)
            self.assertEqual(receipt["fixed_files"], 3)
            manifest = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(manifest["mode"], "parallel"); self.assertEqual(manifest["route_node"], "execute")
            self.assertTrue(manifest["chain_id"].startswith("ssc-execute-"))
            ids = [s["subsession_id"] for s in manifest["sessions"]]
            self.assertEqual(ids, [f"ss-{manifest['chain_id'][4:]}-model", f"ss-{manifest['chain_id'][4:]}-engine"])
            self.assertEqual([s["adapter"] for s in manifest["sessions"]], ["claude", "codex"])
            self.assertEqual([s["expected_round_trips"] for s in manifest["sessions"]], [2, 3])
            self.assertEqual([s["node"] for s in manifest["sessions"]], ["execute-slice-1", "execute-slice-2"])
            for session in manifest["sessions"]:
                self.assertTrue(Path(session["phase_brief"]).is_file())
                self.assertIn("commit nothing", Path(session["phase_brief"]).read_text(encoding="utf-8"))
            # deterministic ids: same inputs, same chain id
            again = CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree,
                                      slices_path=slices_path, output_path=output)
            self.assertEqual(again["chain_id"], receipt["chain_id"])
            # the proven manifest is exactly what admission re-proves
            proven = CHAIN.load_manifest(output, route=json.loads(route_path.read_text()) | {"_route_file": str(route_path)},
                                         node=json.loads(route_path.read_text())["nodes"][0])
            self.assertEqual(len(proven["sessions"]), 2)

    def test_next_route_literals_are_disjoint_but_real_globs_are_not_fixed_files(self):
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            names = ["apps/home/src/app/trips/[id]/page.tsx",
                     "apps/home/src/app/[...slug]/page.tsx",
                     "apps/home/src/app/(group)/page.tsx"]
            for name in names:
                path = worktree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("export default function Page() {}\n")
            slices = json.loads(slices_path.read_text())
            slices[0]["fixed_files"] = names[:2]
            slices[1]["fixed_files"] = names[2:]
            slices_path.write_text(json.dumps(slices))
            receipt = CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree,
                                        slices_path=slices_path, output_path=output)
            self.assertEqual((receipt["planned"], receipt["fixed_files"]), ("ok", 3))
            route = json.loads(route_path.read_text())
            route["nodes"][0]["write_scope"] = names
            from stage_session_contract import load_manifest
            manifest = load_manifest(output, route=route, node=route["nodes"][0])
            self.assertEqual(manifest["sessions"][0]["fixed_files"],
                             sorted(str(worktree / name) for name in names[:2]))
            for pattern in ("apps/home/src/app/*/page.tsx", "source/?.py", "source/[ab].py"):
                with self.subTest(pattern=pattern):
                    slices[0]["fixed_files"] = [pattern]
                    slices_path.write_text(json.dumps(slices))
                    with self.assertRaisesRegex(CHAIN.StageSessionError, "fixed-file-must-be-exact"):
                        CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree,
                                          slices_path=slices_path, output_path=output)
    def test_plan_slices_seals_the_routes_worker_pin_over_the_requested_adapter(self):
        """`--pin worker=<h>` is the route's statement about every worker, so the manifest that
        `dispatch-node` later takes as the authority is written with the pinned adapter, whatever
        `--adapter` or a slice's own `adapter` asked for. Owner/frame pins and no pin are untouched."""
        def planned(pins):
            with tempfile.TemporaryDirectory() as td:
                route_path, worktree, slices_path, output = self._fixture(td)
                self._seal_checked_tuples(route_path, ("claude", "codex", "opencode"))
                if pins is not None:
                    route = json.loads(route_path.read_text())
                    route["selection_pins"] = pins
                    route_path.write_text(json.dumps(route), encoding="utf-8")
                config = self._private_defaults(td)
                with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                    for name in ("AGENT_DISPATCH_CURRENT_HARNESS", "AGENT_DISPATCH_CURRENT_TRANSPORT", "AGENT_DISPATCH_CURRENT_SANDBOX"):
                        os.environ.pop(name, None)
                    CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree, slices_path=slices_path,
                                      output_path=output, default_adapter="codex", jobs=Path(td) / "jobs.log")
                return [s["adapter"] for s in json.loads(output.read_text())["sessions"]]
        pin = lambda target, harness: {"contract_version": 1, target: {"harness": harness, "model": None, "effort": None}}
        self.assertEqual(planned(pin("worker", "claude")), ["claude", "claude"])
        self.assertEqual(planned(pin("worker", "opencode")), ["opencode", "opencode"])
        # contrast: no pin / a pin for another target keeps the slice's own adapter or the default
        self.assertEqual(planned(None), ["codex", "codex"])
        self.assertEqual(planned(pin("owner", "claude")), ["codex", "codex"])
        self.assertEqual(planned(pin("frame", "claude")), ["codex", "codex"])

    def test_plan_slices_applies_the_pin_only_while_the_pinned_harness_can_run_the_node(self):
        """An enabled, checked sealed pin is explicit, even outside automatic bands/pool.

        Disabled targets, active limits and missing evidence for the current parent
        still leave the requested adapter in the manifest that dispatch-node follows.
        """
        import dispatch_capacity_evidence as CAPACITY
        def planned(*, policy=None, limits=None, tuples=("claude", "codex"),
                    enabled=("claude", "codex", "opencode"), parent=None, version=4):
            with tempfile.TemporaryDirectory() as td:
                route_path, worktree, slices_path, output = self._fixture(td)
                self._seal_checked_tuples(route_path, tuples)
                route = json.loads(route_path.read_text())
                route["selection_pins"] = {"contract_version": 1, "worker": {"harness": "claude", "model": None, "effort": None}}
                route["dispatch_allocation"] = {"strategy": "balanced", "window": 30, "harness_order": ["codex", "opencode"]}
                if policy is not None:
                    route["nodes"][0]["harness_policy"] = policy
                route_path.write_text(json.dumps(route), encoding="utf-8")
                sealed = route_path.read_bytes()
                config = self._private_defaults(td, enabled=enabled, version=version)
                with mock.patch.object(CAPACITY, "active_limits", return_value=limits or {}), \
                     mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(config)}):
                    for name in ("AGENT_DISPATCH_CURRENT_HARNESS", "AGENT_DISPATCH_CURRENT_TRANSPORT",
                                 "AGENT_DISPATCH_CURRENT_SANDBOX"):
                        os.environ.pop(name, None)  # a manual caller: no runtime parent to filter by
                    if parent:
                        os.environ.update(AGENT_DISPATCH_CURRENT_HARNESS=parent,
                                          AGENT_DISPATCH_CURRENT_TRANSPORT="headless",
                                          AGENT_DISPATCH_CURRENT_SANDBOX="default")
                    CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree, slices_path=slices_path,
                                      output_path=output, default_adapter="codex", jobs=Path(td) / "jobs.log")
                self.assertEqual(route_path.read_bytes(), sealed)
                return [s["adapter"] for s in json.loads(output.read_text())["sessions"]]
        self.assertEqual(planned(), ["claude", "claude"])                                          # usable pin still wins
        self.assertEqual(planned(policy={"primary": ["claude", "codex"]}), ["claude", "claude"])
        self.assertEqual(planned(limits={"claude": {"reset_epoch": 4102444800}}), ["codex", "codex"])   # under a usage limit
        self.assertEqual(planned(policy={"primary": ["codex"], "relief": ["opencode"]}), ["claude", "claude"])
        self.assertEqual(planned(tuples=("codex",)), ["codex", "codex"])                           # no checked tuple for the pin
        self.assertEqual(planned(parent="claude"), ["claude", "claude"])
        self.assertEqual(planned(parent="codex"), ["codex", "codex"])  # only a foreign parent's evidence
        for version in (3, 4):
            for policy in ({"primary": ["claude", "codex"]}, {"primary": ["codex"], "relief": ["opencode"]}):
                with self.subTest(version=version, policy=policy):
                    self.assertEqual(planned(version=version, policy=policy, enabled=("codex", "opencode")),
                                     ["claude", "claude"] if "claude" in policy["primary"] else ["codex", "codex"])
                    # An admitted pin continues; a target absent from both the
                    # sealed pool and node policy remains unavailable.

    def test_plan_slices_cli_keeps_enabled_pin_distinct_from_automatic_pool(self):
        """Public planning honors the pin without rewriting the pool or granting a disabled exception."""
        import subprocess

        for version in (3, 4):
            for pinned, enabled, expected in (
                (True, ("claude", "codex", "opencode"), ["claude", "claude"]),
                (True, ("codex", "opencode"), ["codex", "codex"]),
                (False, ("claude", "codex", "opencode"), ["codex", "codex"]),
            ):
                with self.subTest(version=version, pinned=pinned, enabled=enabled), tempfile.TemporaryDirectory() as td:
                    route_path, worktree, slices_path, output = self._fixture(td)
                    self._seal_checked_tuples(route_path, ("claude", "codex", "opencode"))
                    route = json.loads(route_path.read_text())
                    route["dispatch_allocation"] = {"strategy": "balanced", "window": 30, "harness_order": ["codex", "opencode"]}
                    route["nodes"][0]["harness_policy"] = {
                        "primary": ["codex"], "relief": ["opencode"], "last_resort": [], "promote_relief_below": 0,
                    }
                    if pinned:
                        route["selection_pins"] = {"contract_version": 1, "worker": {"harness": "claude", "model": None, "effort": None}}
                    route_path.write_text(json.dumps(route), encoding="utf-8")
                    sealed = route_path.read_bytes()
                    config = self._private_defaults(td, enabled=enabled, version=version)
                    env = dict(os.environ, DISPATCH_DEFAULTS_CONFIG=str(config),
                               FLEET_USAGE_STATE_DIR=str(Path(td) / "usage"),
                               HEARTING_CAPACITY_PROBE_CLI="/dev/null",
                               AGENT_DISPATCH_CURRENT_HARNESS="claude",
                               AGENT_DISPATCH_CURRENT_TRANSPORT="headless",
                               AGENT_DISPATCH_CURRENT_SANDBOX="default")
                    jobs = Path(td) / "jobs.log"
                    jobs.touch()
                    result = subprocess.run(
                        [sys.executable, str(PATH), "plan-slices", "--route", str(route_path),
                         "--node", "execute", "--worktree", str(worktree), "--slices", str(slices_path),
                         "--output", str(output), "--jobs", str(jobs)],
                        env=env, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(json.loads(result.stdout)["planned"], "ok")
                    manifest = json.loads(output.read_text())
                    self.assertEqual([s["adapter"] for s in manifest["sessions"]], expected)
                    self.assertEqual(route_path.read_bytes(), sealed)
                    self.assertEqual(jobs.read_bytes(), b"")

    def test_plan_slices_worktree_must_be_the_sealed_cwd(self):
        """Round-1 B2: a foreign worktree is refused; omitting it uses the route's cwd."""
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            other = Path(td) / "elsewhere"; other.mkdir()
            with self.assertRaisesRegex(CHAIN.StageSessionError, "plan-slices-worktree-mismatch"):
                CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=other,
                                  slices_path=slices_path, output_path=output)
            self.assertFalse(output.exists())
            receipt = CHAIN.plan_slices(route_path=route_path, node_id="execute",
                                        slices_path=slices_path, output_path=output)
            self.assertEqual(json.loads(output.read_text())["worktree"], str(worktree.resolve()))
            self.assertEqual(receipt["planned"], "ok")

    def test_load_manifest_pins_worktree_to_the_route_cwd(self):
        """Round-2 M1: the common loader, not only plan-slices, refuses a foreign worktree."""
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            CHAIN.plan_slices(route_path=route_path, node_id="execute", slices_path=slices_path, output_path=output)
            route = json.loads(route_path.read_text()) | {"_route_file": str(route_path)}
            node = route["nodes"][0]
            manifest = json.loads(output.read_text())
            foreign = Path(td) / "foreign"; (foreign / "source").mkdir(parents=True)
            for session in manifest["sessions"]:
                session["fixed_files"] = [
                    str(foreign / (Path(f).relative_to(worktree.resolve()) if Path(f).is_absolute() else Path(f)))
                    for f in session["fixed_files"]
                ]
            manifest["worktree"] = str(foreign)
            tampered = Path(td) / "tampered.json"; tampered.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(CHAIN.StageSessionError, "manifest-worktree-mismatch"):
                CHAIN.load_manifest(tampered, route=route, node=node)
            # without a route the loader cannot pin it (the node alone carries the permission)
            self.assertEqual(CHAIN.load_manifest(tampered, node=node)["worktree"], str(foreign.resolve()))

    def test_plan_slices_refuses_overlap_and_leaves_no_files(self):
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td, overlap=True)
            with self.assertRaisesRegex(CHAIN.StageSessionError, "parallel-fixed-file-overlap"):
                CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree,
                                  slices_path=slices_path, output_path=output)
            self.assertFalse(output.exists())
            self.assertEqual([p.name for p in output.parent.iterdir()] if output.parent.exists() else [], [])

    def test_plan_slices_cli_refusal_is_typed(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td, overlap=True)
            result = subprocess.run(
                [sys.executable, str(PATH), "plan-slices", "--route", str(route_path), "--worktree", str(worktree),
                 "--slices", str(slices_path), "--output", str(output)],
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 65, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["planned"], "refused"); self.assertEqual(receipt["fallback"], "single-session-required")
            self.assertIn("parallel-fixed-file-overlap", receipt["reason"])
            self.assertIn("utilities/stage-dispatch-fallback.py --route ", receipt["next_action"])
            self.assertIn("--node execute", receipt["next_action"])

    @staticmethod
    def _git(*args, cwd):
        import subprocess
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       cwd=cwd, check=True, capture_output=True)

    def _linked(self, td, worktree):
        self._git("commit", "--allow-empty", "-qm", "init", cwd=worktree)
        linked = Path(td) / "linked"
        self._git("worktree", "add", "-q", "-b", "linked-slice", str(linked), cwd=worktree)
        return linked

    def test_worktree_mutating_scope_admits_repo_files_outside_literal_source(self):
        """F1: `source/**` means the whole worktree, so a repository file is in scope."""
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            slices_path.write_text(json.dumps([
                {"id": "a", "files": ["utilities/x.py"], "verify": "true"},
                {"id": "b", "files": ["docs/y.md"], "verify": "true"},
            ]), encoding="utf-8")
            receipt = CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree,
                                        slices_path=slices_path, output_path=output)
            self.assertEqual(receipt["planned"], "ok")
            # a literal scope is still enforced
            route = json.loads(route_path.read_text())
            route["nodes"][0]["write_scope"] = ["dev_logs/**"]
            route_path.write_text(json.dumps(route), encoding="utf-8")
            with self.assertRaisesRegex(CHAIN.StageSessionError, "parallel-fixed-file-outside-write-scope"):
                CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=worktree,
                                  slices_path=slices_path, output_path=output)

    def test_plan_slices_accepts_a_linked_worktree_of_the_route_repository(self):
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            linked = self._linked(td, worktree)
            receipt = CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=linked,
                                        slices_path=slices_path, output_path=output)
            self.assertEqual(receipt["planned"], "ok")
            self.assertEqual(json.loads(output.read_text())["worktree"], str(linked.resolve()))

    def test_plan_slices_defaults_to_the_callers_linked_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            linked = self._linked(td, worktree)
            cwd = os.getcwd()
            try:
                os.chdir(linked)
                CHAIN.plan_slices(route_path=route_path, node_id="execute",
                                  slices_path=slices_path, output_path=output)
                self.assertEqual(json.loads(output.read_text())["worktree"], str(linked.resolve()))
            finally:
                os.chdir(cwd)

    def test_plan_slices_refuses_a_foreign_repository(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            route_path, worktree, slices_path, output = self._fixture(td)
            foreign = Path(td) / "foreign"
            subprocess.run(["git", "init", "-q", str(foreign)], check=True)
            with self.assertRaisesRegex(CHAIN.StageSessionError, "plan-slices-worktree-mismatch"):
                CHAIN.plan_slices(route_path=route_path, node_id="execute", worktree=foreign,
                                  slices_path=slices_path, output_path=output)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
