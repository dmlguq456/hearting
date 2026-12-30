#!/usr/bin/env python3
"""A step the owner runs itself is printed with its exact command only in the simplest settled case; otherwise one
line says what is missing. A resource start is printed only when the route's own cycle is bound, its declared smoke
attestation passes the runner's `verify` and records its execution environment, no `<slug>/_internal/configs` is one
level below a fixed seal path (the cycle's `experiments`, or where `config-seal` writes for a node of the route; smoke
outputs beside it change nothing), and the registry holds no run of that
route node (the runner's route file and node match); a sealed config that may exist is named in the order the runner
accepts. A GPU-free host payload node needs neither, so its start is printed once its cycle is bound and no run of
it stands. An owner-run stage's completion runs as printed in the
owner's environment. Rendered in the parent session (no attempt of its own) for whoever reads it there, the same
completion names the `--attempt-id` it needs and runs as printed; `complete` itself is unchanged (no id is refused, a
bare route id is no file), and the lines only the owner reads keep its form. A ship `deploy` points at its parent
deploy handback when a request is beside the registry its caller resolved (an explicit one, else the one `complete`
defaults to), else at its owner completion, which names no other registry: that completion never closes `deploy` past
a parent deploy still running beside the owner's registry.

Fabricated staged routes of the real recipes, no model: a measurement route (`smoke` then a `resource-runner`
node), lab eval graphs, a ship route whose owner-run setup stage is followed by dispatched reviews, and the parent
session closing stages inline. Expected paths are computed from the route and its cycle record, never read back
from the printed text. The resource payload is a one-line Python print under a fake `nvidia-smi`.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import base64
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


R = load("human_step_route", "utilities/capability-route.py")
F = load("human_step_fallback", "utilities/stage-dispatch-fallback.py")
import artifact_producer  # noqa: E402
import dispatch_completion_join as JOIN  # noqa: E402
import dispatch_contract_gates as GATES  # noqa: E402
import dispatch_stage_advance as ADVANCE  # noqa: E402
from gpu_execution_sandbox import host_payload_nodes  # noqa: E402
import workflow_state as WS  # noqa: E402
import worker_bootstrap as W  # noqa: E402

PAYLOAD = [sys.executable, "-c", "print('fixture payload')"]
REPLACE = "replace only `<approved command>` with the approved payload command"
REPLACE_TRAINING = ("replace `<approved command>` with the approved payload command and `<output folder>` with the folder "
                    "that will directly hold its `tensorboard/`, `logs/epochs.jsonl` or `progress.json`; leave "
                    "`--output-dir` out when it writes none")
MAYBE_SEALED = ("full-run has no start command yet: if a sealed config manifest exists, make the smoke again bound "
                "to that manifest, then start with its run id as `--run-id` and `--config-manifest <that manifest>`")
ROUTE_TOOL = str(ROOT / "utilities/capability-route.py")


class HumanRunStepCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = self.base = Path(self.tmp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        for argv in (["init", "-q"], ["config", "user.email", "fixture@example.test"], ["config", "user.name", "F"]):
            subprocess.run(["git", "-C", str(self.repo), *argv], check=True)
        (self.repo / "README").write_text("fixture\n")
        (self.repo / "configs").mkdir()
        (self.repo / "configs" / "train.yaml").write_text("config:\n  lr: 0.001\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "README", "configs"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "init"], check=True)
        self.art = base / ".agent_reports"
        self.art.mkdir()
        self.jobs = base / "dispatch" / "jobs.log"
        self.jobs.parent.mkdir()
        self.jobs.write_text("")
        fakebin = base / "fake-bin"
        fakebin.mkdir()
        smi = fakebin / "nvidia-smi"
        smi.write_text("#!/bin/sh\nprintf '0, GPU-TEST, NVIDIA Test GPU, 0, 40960, 0\\n'\n")
        smi.chmod(0o755)
        kept = {k: v for k, v in os.environ.items()
                if not k.startswith(("AGENT_", "HEARTING_DISPATCH", "CODEX_DISPATCH"))}
        # Completion CLI calls can launch a detached interim checkpoint.
        # This fixture checks completion commands and removes its artifact root on exit.
        self.env = {**kept, "AGENT_HOME": str(ROOT), "AGENT_ARTIFACT_ROOT": str(self.art),
                    "AGENT_ARTIFACT_CHECKPOINT": "off",
                    "AGENT_MODEL_GOVERNOR_ROOT": str(self.art / ".runtime/model-worker-governor"),
                    "AGENT_DISPATCH_JOBS": str(self.jobs),
                    "AGENT_RESOURCE_RUN_INDEX": str(base / "resource-index.json"),
                    "DISPATCH_DEFAULTS_CONFIG": str(ROOT / "profiles/dispatch-defaults.yaml"),
                    "PATH": str(fakebin) + os.pathsep + kept.get("PATH", "")}
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- fixtures ------------------------------------------------------------------------------------------

    def evidence(self, parent="codex"):
        def legs(child):
            return {"parent_harness": parent, "parent_transport": "headless",
                    "parent_sandbox": R.WRAPPER_PARENT_SANDBOXES.get(parent, ["workspace-write"])[0],
                    "child_harness": child, "launch_authority": "conductor", "status": "supported",
                    "probe_source": "fixture", "probe_time": "2026-07-16T00:00:00Z", "failure_class": "",
                    "checked_worktree": str(self.repo.resolve()), "failure_scope": "none",
                    "codex_command": "ok" if child == "codex" else "not-applicable", "retry_on_isolated_worktree": 0}
        return {"tuples": [legs("codex"), legs("claude")], "native_subagent": [{
            "harness": "codex", "transport": "headless", "execution_surface": "codex-native-subagent",
            "registered_worker": False, "status": "unsupported", "check_source": "fixture"}]}

    def publish(self, route, bind):
        path = R.canonical_route_path(self.art, route["route_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(route))
        if bind:
            self.cycle_env = artifact_producer.prepare_route_artifact_env(path, start=True, jobs=self.jobs)
            self.output = self.cycle_env["AGENT_ARTIFACT_OUTPUT_DIR"]
        return route, path

    def compose(self, capability, mode, *, bind=True, key="human-step-fixture"):
        """A sealed staged route of the real recipe at its canonical path, its cycle bound unless `bind=False`."""
        gate = {"spec_read": {"satisfied": True, "source": "fixture"}, "drift_verdict": "within-spec",
                "workflow_mode": "tracked", "artifact_guard": {"satisfied": True, "source": "fixture"}}
        route = R.compile_route(capability, mode, "standard", self.repo, self.art, transport="headless",
                                tracking="tracked", tracked_gate_evidence=gate, dispatch_evidence=self.evidence(),
                                frameless=True, campaign_key=key)
        return self.publish(route, bind)

    def compose_graph(self, graph, key):
        route = R.compose_route(
            capability="autopilot-lab", capability_mode="eval", shape="staged", graph=graph, slug="human-step",
            cwd=self.repo, artifact_root=self.art, spec_read="fixture", campaign_key=key, frameless=True,
            dispatch_evidence=self.evidence("claude"), registered_headless_evidence={"candidates": [
                {"harness": h, "transport": "headless", "surface": "registered-headless", "status": "supported",
                 "probe_source": "fixture", "probe_time": "2026-07-20T00:00:00Z"} for h in ("codex", "claude")]})
        return self.publish(route, True)

    def cycle_output(self, route):
        """The route's cycle output directory from its cycle record (independent of anything printed)."""
        record = artifact_producer.route_cycle_for(self.art, route)
        return artifact_producer.cycle_dir(self.art, record["campaign_id"], record["cycle_id"], record) / "artifacts"

    def node(self, route, node_id):
        return next(n for n in route["nodes"] if n["id"] == node_id)

    def owner_env(self, route, path, output=None):
        """The registered owner's environment: its own attempt and route binding (no node), its bound cycle."""
        return {**self.env, "AGENT_DISPATCH_ATTEMPT_ID": unique_attempt_id("att-human-step-owner"),
                "AGENT_ROUTE_FILE": str(path), "AGENT_ROUTE_ID": route["route_id"], "AGENT_ROUTE_NODE": "",
                "AGENT_ARTIFACT_OUTPUT_DIR": output or self.output}

    def parent_env(self):
        """The parent session's environment: no dispatch attempt, only its caller harness."""
        env = {k: v for k, v in self.env.items() if not k.startswith("AGENT_DISPATCH_")}
        return {**env, "AGENT_DISPATCH_CALLER_HARNESS": "claude"}

    def route_steps(self, path, output=None):
        args = SimpleNamespace(worker_type="owner", route_file=str(path), route_node=None)
        return W.owner_route_steps_prompt(args, {"AGENT_ARTIFACT_OUTPUT_DIR": output or self.output})

    def step_line(self, text, node_id):
        """The line printed under node `node_id`'s Route steps line, or None."""
        found = re.search(rf"^\d+\. {re.escape(node_id)}\b.*\n   ((?:start|complete|{re.escape(node_id)})\b.*)$",
                          text, re.M)
        return found.group(1) if found else None

    def command_in(self, line):
        found = re.search(r"yourself: `([^`]+)`", line or "")
        self.assertIsNotNone(found, line)
        return found.group(1)

    def next_ready(self, route, path, finished, successor):
        meta = {"dispatch_depth": "2", "worker_type": "review", "route_file": str(path), "route_id": route["route_id"],
                "route_hash": route["route_hash"], "note": "completed-marker", "route_node": finished,
                "attempt_id": "att-finished"}
        with mock.patch.object(JOIN, "exact_attempt_row", return_value=SimpleNamespace(metadata=meta)), \
             mock.patch.object(ADVANCE, "completed_nodes", return_value=set()), \
             mock.patch.object(ADVANCE, "started_nodes", return_value=set()), \
             mock.patch.object(ADVANCE, "runnable_successors", return_value=[self.node(route, successor)]):
            return JOIN._next_ready_start_lines({"children": [{"attempt_id": "att-finished"}]}, str(self.jobs))

    def run_printed(self, command, env, **replace):
        for placeholder, value in replace.items():
            command = command.replace(placeholder, value)
        return subprocess.run(shlex.split(command), text=True, capture_output=True, env=env, cwd=self.repo)

    def complete(self, *argv, env):
        return subprocess.run([sys.executable, ROUTE_TOOL, "complete", *argv], text=True, capture_output=True,
                              env=env, cwd=self.repo)

    def attest(self, output, manifest=None, payload=PAYLOAD, inputs=()):
        output.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([sys.executable, str(ROOT / "tools/smoke-attestation.py"), "attest", "--input",
                        str(self.repo / "README"), *(a for i in inputs for a in ("--input", str(i))),
                        "--cwd", str(self.repo), "--output", str(output),
                        *(["--config-manifest", str(manifest)] if manifest else []), "--", *payload],
                       check=payload == PAYLOAD, capture_output=True, env=self.env)

    def run_to_end(self, command, env, registry, run_id, log, payload=PAYLOAD):
        curves = self.base / "curves"  # the training writes it later: it is not there at the start
        started = self.run_printed(command, env, **{"<approved command>": shlex.join(payload),
                                                    "<output folder>": str(curves)})
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertEqual(json.loads(Path(registry).read_text())["runs"][run_id]["output_dir"], str(curves.resolve()))
        deadline = time.monotonic() + 20
        while not Path(str(log) + ".exit").exists() and time.monotonic() < deadline:
            time.sleep(.05)
        reaped = subprocess.run([sys.executable, str(ROOT / "utilities/resource-runner.py"), "--registry",
                                 str(registry), "reap", "--run-id", run_id], text=True, capture_output=True, env=self.env)
        self.assertEqual(reaped.returncode, 0, reaped.stderr)
        self.assertEqual((json.loads(reaped.stdout)["status"], json.loads(reaped.stdout)["exit_code"]), ("succeeded", 0))
        self.assertIn("fixture payload", Path(log).read_text())
        return json.loads(Path(registry).read_text())["runs"][run_id]

    def status(self, path, *extra, env=None):
        result = subprocess.run([sys.executable, str(ROOT / "utilities/workflow-supervisor.py"), "status", "--route",
                                 str(path), "--jobs", str(self.jobs), *extra], text=True, capture_output=True,
                                env=env or self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def expected_argv(self, route, path, out, run_id, attestation):
        return {"--registry": str(out / "resource-runs.json"), "--run-id": run_id, "--cwd": str(self.repo.resolve()),
                "--log": str(out / "logs" / f"{run_id}.log"), "--route": str(path), "--node": "full-run",
                "--smoke-attestation": str(attestation)}

    def assert_argv(self, command, expected, manifest=None):
        argv = shlex.split(command)
        self.assertEqual(Path(argv[1]).name, "resource-runner.py")
        self.assertEqual({flag: argv[argv.index(flag) + 1] for flag in expected}, expected)
        self.assertEqual(argv[argv.index("--config-manifest") + 1] if "--config-manifest" in argv else None, manifest)
        self.assertTrue(command.endswith(" --output-dir '<output folder>' -- <approved command>"), command)

    # -- resource start ------------------------------------------------------------------------------------

    def test_a_measurement_route_prints_one_resource_start_everywhere_and_it_runs_as_printed(self):
        route, path = self.compose("autopilot-lab", "setup")
        out = self.cycle_output(route)
        attestation = out / "reviews" / "smoke-attestation.json"
        self.assertEqual(self.step_line(self.route_steps(path), "full-run"),
                         f"full-run has no start command yet: it needs a verified smoke attestation — {attestation}")
        self.attest(attestation)
        line = self.step_line(self.route_steps(path), "full-run")
        command = self.command_in(line)
        self.assertEqual(line, f"start full-run yourself: `{command}` ({REPLACE_TRAINING})")
        run_id = f"{route['route_id']}-full-run"
        self.assert_argv(command, self.expected_argv(route, path, out, run_id, attestation))
        # The receipt after smoke, the read-only check, the stage-start refusal, the run-verify gate and the
        # supervisor status print the same line.
        self.assertEqual(self.next_ready(route, path, "smoke", "full-run"), [f"Next ready: {line}"])
        evidence = out / "check.md"
        evidence.write_text("fixture\n")
        checked = self.complete("--route", str(path), "--node", "full-run", "--evidence", str(evidence), "--check",
                                env=self.owner_env(route, path))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertTrue(json.loads(checked.stdout)["next_action"].startswith(line + "; "), checked.stdout)
        with self.assertRaises(ValueError) as refused:
            F.load_node(path, "full-run", "start")
        self.assertEqual(str(refused.exception), f"route node full-run is not a dispatched stage; {line}")
        with self.assertRaises(GATES.DispatchContractError) as missing:
            GATES.completion_marker_gate(str(path), "run-verify", "dry-run", ROOT, self.jobs)
        self.assertEqual(missing.exception.reason, "completion-marker-missing")
        self.assertTrue(missing.exception.next_action.endswith("; " + line), missing.exception.next_action)
        ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=str(self.jobs))
        for node_id in ("scaffold", "smoke"):
            ledger.record(node_id, "RUNNING")
            ledger.record(node_id, "STAGE_SUCCEEDED")
        self.assertIn(f"\nnext step  {line}\n", self.status(path))
        self.assertEqual(json.loads(self.status(path, "--json"))["next_steps"], {"full-run": line})
        # Run it as printed in the owner's environment, the approved payload in place of the placeholder.
        self.run_to_end(command, self.owner_env(route, path), out / "resource-runs.json", run_id,
                        out / "logs" / f"{run_id}.log")
        held = W.human_run_step(route, path, self.node(route, "full-run"))
        self.assertTrue(held.startswith(f"full-run has no start command yet: this route node already has run {run_id} "
                                        f"(succeeded) in {out / 'resource-runs.json'} — "), held)
        self.assertNotIn("<approved command>", self.route_steps(path))

    def test_any_run_of_this_route_node_is_reported_with_its_state_instead_of_a_start(self):
        route, path = self.compose("autopilot-lab", "setup")
        out = self.cycle_output(route)
        attestation = out / "reviews" / "smoke-attestation.json"
        self.attest(attestation)
        registry, node = out / "resource-runs.json", self.node(route, "full-run")
        mine = {"route_id": route["route_id"], "node": "full-run"}

        def status(run_id):
            return shlex.join(["python3", str(ROOT / "utilities/resource-runner.py"), "--registry", str(registry),
                               "status", "--run-id", run_id])
        # Found by route and node whatever its name, in every state, an unknown one included.
        for state in ("launching", "running", "succeeded", "failed", None):
            with self.subTest(state=state):
                row = {**mine, **({"status": state} if state else {})}
                registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-existing-run": row}}))
                self.assertEqual(W.human_run_step(route, path, node),
                                 "full-run has no start command yet: this route node already has run "
                                 f"fixture-existing-run ({state or 'state unknown'}) in {registry} — read it with "
                                 f"`{status('fixture-existing-run')}`; start nothing new")
        # A row with no route id is matched as the runner matches it, by route file and node.
        run_id = f"{route['route_id']}-full-run"
        legacy = {"node": "full-run", "route": str(path.resolve()), "status": "succeeded"}
        for runs, held in (({"fixture-legacy-run": legacy}, "fixture-legacy-run (succeeded)"),
                           ({run_id: {"node": "other", "route": "/elsewhere/route.json"}}, f"{run_id} (state unknown)")):
            registry.write_text(json.dumps({"schema_version": 1, "runs": runs}))
            self.assertTrue(W.human_run_step(route, path, node).startswith(
                f"full-run has no start command yet: this route node already has run {held} in {registry}"), runs)
        # Another route's run of the same node, by id or by route file, is not this route node's: the start is printed.
        for other in ({"route_id": "rt-" + "0" * 16, "route": "/elsewhere/route.json"}, {"route": "/elsewhere/route.json"}):
            registry.write_text(json.dumps({"schema_version": 1, "runs": {
                "fixture-other-route": {**other, "node": "full-run", "status": "running"}}}))
            self.assert_argv(self.command_in(W.human_run_step(route, path, node)),
                             self.expected_argv(route, path, out, run_id, attestation))
        registry.write_text("{not json")
        self.assertEqual(W.human_run_step(route, path, node),
                         f"full-run has no start command yet: {registry} cannot be read — read its runs of this node "
                         "there before starting one")

    def test_a_failed_run_is_followed_by_the_next_attempt_and_it_runs_as_printed(self):
        route, path = self.compose("autopilot-lab", "setup")
        out, node = self.cycle_output(route), self.node(route, "full-run")
        attestation, registry = out / "reviews" / "smoke-attestation.json", out / "resource-runs.json"
        self.attest(attestation)
        env, run_id = self.owner_env(route, path), f"{route['route_id']}-full-run"
        broken = [sys.executable, "-c", "raise SystemExit(7)"]
        with self.assertRaises(AssertionError):  # the fixture payload's own success checks
            self.run_to_end(self.command_in(W.human_run_step(route, path, node)), env, registry, run_id,
                            out / "logs" / f"{run_id}.log", payload=broken)
        first = json.loads(registry.read_text())["runs"][run_id]
        self.assertEqual((first["status"], first["exit_code"]), ("failed", 7))
        line = W.human_run_step(route, path, node)
        command = self.command_in(line)
        self.assertEqual(line, f"start full-run yourself: `{command}` (run {run_id} ended failed and stays as the "
                               "record; once the cause is fixed, this starts the next attempt within the approved "
                               f"scope, with its own output location; {REPLACE_TRAINING})")
        self.assert_argv(command, self.expected_argv(route, path, out, f"{run_id}__a1", attestation))
        self.run_to_end(command, env, registry, f"{run_id}__a1", out / "logs" / f"{run_id}__a1.log")
        self.assertEqual(json.loads(registry.read_text())["runs"][run_id], first)
        self.assertIn(f"already has run {run_id} (failed), run {run_id}__a1 (succeeded) in ",
                      W.human_run_step(route, path, node))
        # A run a person cancelled, or one whose end is not proven, still names itself and no new start.
        for change in ({"cancel_requested": True}, {"exit_code": 0}):
            with self.subTest(change=change):
                registry.write_text(json.dumps({"schema_version": 1, "runs": {run_id: {**first, **change}}}))
                self.assertIn("; start nothing new", W.human_run_step(route, path, node))

    def test_the_cycle_comes_from_the_route_itself_never_from_an_inherited_cycle(self):
        bound, bound_path = self.compose("autopilot-lab", "setup", key="bound-a")
        self.attest(self.cycle_output(bound) / "reviews" / "smoke-attestation.json")
        other, other_path = self.compose("autopilot-lab", "setup", bind=False, key="unbound-b")
        owner_a = self.owner_env(bound, bound_path)
        with mock.patch.dict(os.environ, owner_a):
            line = W.human_run_step(other, other_path, self.node(other, "full-run"))
            steps = self.route_steps(other_path, output=self.output)
        unbound = ("full-run has no start command yet: its resource-runner.py start needs this route's bound cycle "
                   "(run registry and log path)")
        self.assertEqual(line, unbound)
        self.assertEqual(self.step_line(steps, "full-run"), unbound)
        evidence = self.base / "check.md"
        evidence.write_text("fixture\n")
        checked = self.complete("--route", str(other_path), "--node", "full-run", "--evidence", str(evidence),
                                "--check", env=owner_a)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertTrue(json.loads(checked.stdout)["next_action"].startswith(unbound + "; "), checked.stdout)
        self.assertNotIn(self.output, checked.stdout)
        # A ship route with no bound cycle: its setup completion would be refused (`inline-evidence-no-bound-cycle`),
        # so no command is printed.
        ship, ship_path = self.compose("autopilot-ship", "default", bind=False, key="unbound-ship")
        self.assertEqual(self.step_line(self.route_steps(ship_path, output="/nonexistent"), "release-setup"),
                         "release-setup has no completion command yet: its evidence needs this route's bound cycle")

    def test_the_smoke_attestation_comes_from_the_declared_input(self):
        route, path = self.compose("autopilot-lab", "eval", key="eval-default")
        self.assertEqual(W.human_run_step(route, path, self.node(route, "eval-run")),
                         "eval-run has no start command yet: it needs a smoke attestation this route does not "
                         "produce — pass it as `--smoke-attestation <file>`")
        # A graph with eval-smoke reads the attestation that stage writes in this cycle (`part_io`).
        route, path = self.compose_graph("eval-smoke,eval-run,metrics,report", "eval-smoke")
        attestation = self.cycle_output(route) / "reviews" / "smoke-attestation.json"
        needed = f"eval-run has no start command yet: it needs a verified smoke attestation — {attestation}"
        self.assertEqual(W.human_run_step(route, path, self.node(route, "eval-run")), needed)
        # A smoke that did not pass is no attestation the runner accepts.
        self.attest(attestation, payload=[sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(json.loads(attestation.read_text())["status"], "failed")
        self.assertEqual(W.human_run_step(route, path, self.node(route, "eval-run")), needed)
        self.attest(attestation)
        line = W.human_run_step(route, path, self.node(route, "eval-run"))
        argv = shlex.split(self.command_in(line))
        self.assertEqual(argv[argv.index("--smoke-attestation") + 1], str(attestation))
        # An evaluation declares no training output: its start has no output-folder place to fill.
        self.assertNotIn("--output-dir", line)
        self.assertTrue(line.endswith(f" -- <approved command>` ({REPLACE})"), line)
        # A graph without it reads the prior cycle's attestation compose sealed as an input source.
        prior, _ = self.compose("autopilot-lab", "eval", key="eval-fill")
        earlier = self.cycle_output(prior) / "reviews" / "smoke-attestation.json"
        self.attest(earlier)
        (earlier.parent.parent / "eval-spec.md").write_text("fixture\n")
        route, path = self.compose_graph("eval-run,metrics,report", "eval-fill")
        self.assertIn("smoke-attestation", self.node(route, "eval-run")["input_sources"])
        argv = shlex.split(self.command_in(W.human_run_step(route, path, self.node(route, "eval-run"))))
        self.assertEqual(Path(argv[argv.index("--smoke-attestation") + 1]).resolve(), earlier.resolve())
        # Once an input it hashes changes, the runner's `verify` refuses it, and so no start is printed.
        (self.repo / "README").write_text("changed after the smoke\n")
        self.assertEqual(W.human_run_step(route, path, self.node(route, "eval-run")),
                         f"eval-run has no start command yet: it needs a verified smoke attestation — "
                         f"{Path(argv[argv.index('--smoke-attestation') + 1])}")

    def seal(self, route, path):
        """The existing `config-seal` run from this route's smoke node; returns the manifest and its path."""
        sealed = subprocess.run([sys.executable, str(ROOT / "tools/lab-config-provenance.py"), "seal", "--repo",
                                 str(self.repo), "--config", "configs/train.yaml", "--slug", "fixture-run", "--artifact-root",
                                 str(self.art)], text=True, capture_output=True, cwd=self.repo,
                                env={**self.env, **self.cycle_env, "AGENT_ROUTE_FILE": str(path),
                                     "AGENT_ROUTE_ID": route["route_id"], "AGENT_ROUTE_NODE": "smoke"})
        self.assertEqual(sealed.returncode, 0, sealed.stderr)
        manifest = json.loads(sealed.stdout)
        return manifest, Path(manifest["snapshot_path"]).parent / f"{manifest['run_id']}.manifest.json"

    def attested_setup(self):
        """A setup route whose smoke attestation passes and binds no config; its full-run start is printed."""
        route, path = self.compose("autopilot-lab", "setup")
        out, node = self.cycle_output(route), self.node(route, "full-run")
        self.attest(out / "reviews" / "smoke-attestation.json")
        return route, path, out, node

    def test_full_run_reads_a_corrected_smoke_after_a_blocking_verdict(self):
        route, path = self.compose("autopilot-lab", "setup")
        out = self.cycle_output(route)
        smoke, run = self.node(route, "smoke"), self.node(route, "full-run")
        declared = out / smoke["outputs"][0]
        self.attest(declared, payload=[sys.executable, "-c", "raise SystemExit(1)"])
        self.assertEqual(json.loads(declared.read_text())["status"], "failed")
        meta = ",".join(["attempt_schema_version=2", "dispatch_depth=2", "transport=headless",
                         "execution_surface=registered-headless", "registered_worker=1",
                         "fallback_hop=same-harness-headless", "attempt_id=att-blocked-smoke",
                         "worker_type=review", f"route_id={route['route_id']}", f"route_hash={route['route_hash']}",
                         "route_node=smoke", "note=completed-review-blocking", "failure_class=fail",
                         "review_artifact_b64=" + base64.urlsafe_b64encode(os.fsencode(declared)).decode().rstrip("="),
                         "review_artifact_sha256=" + hashlib.sha256(declared.read_bytes()).hexdigest()])
        with self.jobs.open("a") as handle:
            handle.write("\t".join(["fixture", "done", "repo", "worktree", "smoke", meta]) + "\n")

        def guidance():
            return W.human_run_step(route, path, run, self.jobs)

        self.assertIn("needs a verified smoke attestation", guidance())
        # Write the second result at the exact location the reviewer receives.
        revised = GATES.reopened_output_path(route, smoke, self.jobs, out)
        self.attest(Path(revised) if revised else declared)
        self.assert_argv(self.command_in(guidance()), self.expected_argv(
            route, path, out, f"{route['route_id']}-full-run", declared))
        (self.repo / "README").write_text("changed after the smoke\n")
        self.assertIn("needs a verified smoke attestation", guidance())

    def test_with_nothing_at_a_fixed_seal_path_the_exact_start_is_printed(self):
        route, path, out, node = self.attested_setup()
        # Where `config-seal` writes for smoke (`reviews/smoke/**`) and scaffold (`config/**`), and the cycle's
        # `experiments`: nothing is there.
        for seal in (out / "reviews" / "smoke" / "experiments", out / "config" / "experiments", out / "experiments"):
            self.assertFalse(os.path.lexists(seal), seal)
        self.assert_argv(self.command_in(W.human_run_step(route, path, node)), self.expected_argv(
            route, path, out, f"{route['route_id']}-full-run", out / "reviews" / "smoke-attestation.json"))

    def test_with_smoke_outputs_but_no_sealed_configs_in_experiments_the_exact_start_runs_as_printed(self):
        route, path, out, node = self.attested_setup()
        # The real form: smoke wrote its outputs under the cycle's `experiments/<slug>/` (an `_internal/` note, a file
        # beside the slug such as `_RUNLOG.md`), and no `config-seal` ran, so no `_internal/configs` is there.
        slug = out / "experiments" / "fixture-run"
        (slug / "smoke").mkdir(parents=True)
        (slug / "smoke" / "stdout.log").write_text("fixture smoke\n")
        (slug / "run.json").write_text("{}\n")
        (slug / "_internal").mkdir()
        (slug / "_internal" / "inline-reason.md").write_text("fixture\n")
        (out / "experiments" / "_RUNLOG.md").write_text("| fixture-run | pending |\n")
        run_id, registry = f"{route['route_id']}-full-run", out / "resource-runs.json"
        command = self.command_in(W.human_run_step(route, path, node))
        self.assert_argv(command, self.expected_argv(route, path, out, run_id, out / "reviews" / "smoke-attestation.json"))
        self.run_to_end(command, self.owner_env(route, path), registry, run_id, out / "logs" / f"{run_id}.log")

    def test_a_sealed_configs_entry_prints_one_line(self):
        route, path, out, node = self.attested_setup()
        held = self.base / "linked-configs"
        held.mkdir()
        (held / "fixture-run.manifest.json").write_text("{}\n")
        # Under the cycle's `experiments` and where `config-seal` writes for smoke, `_internal/configs` as a directory,
        # a link (one whose target cannot be followed included) or a file.
        for experiments in (out / "experiments", out / "reviews" / "smoke" / "experiments"):
            configs = experiments / "fixture-run" / "_internal" / "configs"
            for make in (lambda: configs.mkdir(), lambda: configs.symlink_to(held, target_is_directory=True),
                         lambda: configs.symlink_to(self.base / "unmounted", target_is_directory=True),
                         lambda: configs.write_text("fixture\n")):
                configs.parent.mkdir(parents=True, exist_ok=True)
                make()
                self.assertEqual(W.human_run_step(route, path, node), MAYBE_SEALED, configs)
                configs.rmdir() if configs.is_dir() and not configs.is_symlink() else configs.unlink()
            shutil.rmtree(experiments)
        self.command_in(W.human_run_step(route, path, node))

    def test_only_a_file_beside_the_slugs_is_passed_over(self):
        route, path, out, node = self.attested_setup()
        # `_RUNLOG.md` beside the slugs is not a slug. Inside a slug, an `_internal` that is a file is not a form the
        # check decides, so it prints one line rather than the start.
        slug = out / "experiments" / "fixture-run"
        slug.mkdir(parents=True)
        (out / "experiments" / "_RUNLOG.md").write_text("| fixture-run | pending |\n")
        (slug / "_internal").write_text("fixture\n")
        self.assertEqual(W.human_run_step(route, path, node), MAYBE_SEALED)
        (slug / "_internal").unlink()
        self.command_in(W.human_run_step(route, path, node))

    def test_an_error_while_listing_or_checking_experiments_prints_one_line(self):
        route, path, out, node = self.attested_setup()
        (out / "experiments" / "fixture-run").mkdir(parents=True)
        real_listdir, real_lstat, real_stat = os.listdir, os.lstat, os.stat

        def failing_listdir(target, *args, **kwargs):
            if Path(target).name == "experiments":
                raise OSError(errno.EIO, "fixture I/O error", str(target))
            return real_listdir(target, *args, **kwargs)

        def failing_lstat(target, *args, **kwargs):
            if Path(target).name == "configs":
                raise PermissionError(errno.EACCES, "fixture permission error", str(target))
            return real_lstat(target, *args, **kwargs)

        def failing_stat(target, *args, **kwargs):
            if isinstance(target, (str, os.PathLike)) and Path(target).name == "fixture-run":
                raise OSError(errno.EIO, "fixture I/O error", str(target))
            return real_stat(target, *args, **kwargs)
        for name, failing in (("listdir", failing_listdir), ("lstat", failing_lstat), ("stat", failing_stat)):
            with self.subTest(name), mock.patch.object(W.os, name, failing):
                self.assertEqual(W.human_run_step(route, path, node), MAYBE_SEALED)
        self.command_in(W.human_run_step(route, path, node))

    def test_the_ordinary_seal_prints_one_line_and_no_run_id(self):
        route, path, out, node = self.attested_setup()
        manifest, _ = self.seal(route, path)
        # The source and snapshot passed as plain inputs: the attestation carries no `config_sha256`.
        attestation = out / "reviews" / "smoke-attestation.json"
        self.attest(attestation, inputs=(self.repo / "configs" / "train.yaml", manifest["snapshot_path"]))
        self.assertNotIn("config_sha256", json.loads(attestation.read_text()))
        line = W.human_run_step(route, path, node)
        self.assertEqual(line, MAYBE_SEALED)
        self.assertNotIn(manifest["run_id"], line)

    def test_the_line_for_a_possible_sealed_config_follows_the_order_the_runner_accepts(self):
        route, path = self.compose("autopilot-lab", "setup")
        out, node = self.cycle_output(route), self.node(route, "full-run")
        manifest, manifest_path = self.seal(route, path)
        run_id, registry, attestation = manifest["run_id"], out / "resource-runs.json", out / "reviews" / "smoke-attestation.json"
        log = out / "logs" / f"{run_id}.log"
        start = shlex.join([sys.executable, str(ROOT / "utilities/resource-runner.py"), "--registry", str(registry),
                            "start", "--run-id", run_id, "--cwd", str(self.repo.resolve()), "--log", str(log), "--route",
                            str(path), "--node", "full-run", "--smoke-attestation", str(attestation),
                            "--config-manifest", str(manifest_path)]) + " -- <approved command>"
        # The smoke made before the manifest is bound: the runner refuses the manifest's run id with it.
        self.attest(attestation, inputs=(self.repo / "configs" / "train.yaml", manifest["snapshot_path"]))
        self.assertEqual(W.human_run_step(route, path, node), MAYBE_SEALED)
        refused = self.run_printed(start, self.owner_env(route, path), **{"<approved command>": shlex.join(PAYLOAD)})
        self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
        self.assertIn("config provenance does not match smoke attestation", refused.stderr)
        # In the line's order: the smoke again bound to the manifest, then its run id and `--config-manifest`.
        # The manifest is now the exactly-one match, so the line is the exact start command itself.
        self.attest(attestation, manifest_path)
        self.assertEqual(json.loads(attestation.read_text())["config_sha256"], manifest["snapshot_sha256"])
        command = self.command_in(W.human_run_step(route, path, node))
        self.assert_argv(command, self.expected_argv(route, path, out, run_id, attestation),
                         manifest=str(manifest_path))
        row = self.run_to_end(command, self.owner_env(route, path), registry, run_id, log)
        self.assertEqual((row["config_sha256"], row["config_ref"], row["source_commit"]),
                         (manifest["snapshot_sha256"], manifest["config_ref"], manifest["source_commit"]))

    MAYBE_SEALED_BOUND = ("full-run has no start command yet: a sealed config manifest may exist — if so, pass its run id "
                         "as `--run-id` and add `--config-manifest <that manifest>`")

    def test_a_second_matching_manifest_keeps_the_may_exist_line(self):
        # Two manifests match the attestation equally: never guess between them.
        route, path = self.compose("autopilot-lab", "setup")
        out, node = self.cycle_output(route), self.node(route, "full-run")
        manifest, manifest_path = self.seal(route, path)
        attestation = out / "reviews" / "smoke-attestation.json"
        self.attest(attestation, manifest_path)
        second = manifest_path.parent.parent.parent.parent / "other-run" / "_internal" / "configs" / manifest_path.name
        second.parent.mkdir(parents=True)
        second.write_bytes(manifest_path.read_bytes())
        try:
            self.assertEqual(W.human_run_step(route, path, node), self.MAYBE_SEALED_BOUND)
        finally:
            shutil.rmtree(second.parent.parent.parent)

    def test_a_same_hash_manifest_from_another_source_path_keeps_the_may_exist_line(self):
        # The runner's own comparison refuses a manifest whose source path differs from the
        # attestation's, however equal the hashes: the guidance keeps its one line.
        route, path = self.compose("autopilot-lab", "setup")
        out, node = self.cycle_output(route), self.node(route, "full-run")
        manifest, manifest_path = self.seal(route, path)
        attestation = out / "reviews" / "smoke-attestation.json"
        self.attest(attestation, manifest_path)
        original = manifest_path.read_bytes()
        moved = json.loads(original)
        moved["source_path"] = str(self.repo / "configs" / "other.yaml")
        manifest_path.write_text(json.dumps(moved))
        try:
            self.assertEqual(W.human_run_step(route, path, node), self.MAYBE_SEALED_BOUND)
        finally:
            manifest_path.write_bytes(original)

    def test_a_gpu_free_host_run_prints_its_start_without_an_attestation_and_it_runs_as_printed(self):
        route, path = self.compose_graph("host-run,metrics,report", "host-eval")
        self.assertIn("host-run", host_payload_nodes(route))
        out, node, run_id = self.cycle_output(route), self.node(route, "host-run"), f"{route['route_id']}-host-run"
        text = self.route_steps(path)
        self.assertNotIn("smoke attestation", text)
        line = self.step_line(text, "host-run")
        self.assertEqual(line, W.human_run_step(route, path, node))
        command, registry = self.command_in(line), out / "resource-runs.json"
        self.assertEqual(line, f"start host-run yourself: `{command}` ({REPLACE_TRAINING})")
        self.assertEqual(shlex.split(command)[2:], [
            "--registry", str(registry), "start", "--run-id", run_id, "--cwd", str(self.repo.resolve()), "--log",
            str(out / "logs" / f"{run_id}.log"), "--route", str(path), "--node", "host-run",
            "--output-dir", "<output folder>", "--", "<approved", "command>"])
        self.run_to_end(command, self.owner_env(route, path), registry, run_id, out / "logs" / f"{run_id}.log")
        self.assertIn(f"already has run {run_id} (succeeded) in {registry}", W.human_run_step(route, path, node))

    def test_an_attestation_with_no_execution_environment_needs_a_new_smoke(self):
        route, path = self.compose("autopilot-lab", "setup")
        attestation = self.cycle_output(route) / "reviews" / "smoke-attestation.json"
        self.attest(attestation)
        data = json.loads(attestation.read_text())
        del data["execution_environment"], data["attestation_hash"]
        digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())
        attestation.write_text(json.dumps({**data, "attestation_hash": "sha256:" + digest.hexdigest()}))
        self.assertEqual(W.human_run_step(route, path, self.node(route, "full-run")),
                         f"full-run has no start command yet: it needs a new smoke — {attestation} records no "
                         "execution environment")

    def test_the_read_only_check_keeps_its_answer_when_the_step_text_cannot_be_imported(self):
        route, path = self.compose("autopilot-lab", "setup")
        evidence = self.cycle_output(route) / "check.md"
        evidence.write_text("fixture\n")
        argv = ["capability-route.py", "complete", "--route", str(path), "--node", "full-run", "--evidence",
                str(evidence), "--check"]
        printed = io.StringIO()
        with mock.patch.dict(sys.modules, {"worker_bootstrap": None}), mock.patch.object(sys, "argv", argv), \
             contextlib.redirect_stdout(printed):
            R.main()
        answer = json.loads(printed.getvalue())
        self.assertEqual((answer["result"], answer["reason"]), ("not-applicable", "owner-closure-review-nodes-only"))
        self.assertTrue(answer["next_action"].startswith("use the resource node's existing start path; "), answer)

    # -- owner-run stages and the parent session -------------------------------------------------------------

    def test_an_owner_run_stage_prints_its_completion_that_runs_as_printed_and_releases_its_successors(self):
        route, path = self.compose("autopilot-ship", "default")
        owner_env = self.owner_env(route, path)
        text = self.route_steps(path)
        line = self.step_line(text, "release-setup")
        command = self.command_in(line)
        self.assertEqual(command, W.inline_complete_command("release-setup", None, path))
        self.assertEqual(shlex.split(command)[2:6], ["complete", "--route", str(path), "--inline"])
        # Deploy with no parent deploy request: the owner completes it with the cycle's deploy record.
        self.assertEqual(self.step_line(text, "deploy"), self.owner_deploy_line(route, path))
        with mock.patch.dict(os.environ, owner_env, clear=True):  # where the owner itself meets the other surfaces
            with self.assertRaises(ValueError) as refused:
                F.load_node(path, "release-setup", "start")
            self.assertEqual(str(refused.exception), f"route node release-setup is not a dispatched stage; {line}")
            with self.assertRaises(GATES.DispatchContractError) as missing:
                GATES.completion_marker_gate(str(path), "security-review", "dry-run", ROOT, self.jobs)
        self.assertEqual(missing.exception.reason, "completion-marker-missing")
        self.assertIn(f"release-setup is run by the route owner itself: {line}", missing.exception.next_action)
        self.assertIn(f"\nnext step  {line}\n", self.status(path, env=owner_env))
        self.assertEqual(json.loads(self.status(path, "--json", env=owner_env))["next_steps"], {"release-setup": line})
        done = self.run_printed(command, owner_env, **{"<one line>": "setup checklist done"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout.splitlines()[1])["status"], "unregistered-complete")
        GATES.completion_marker_gate(str(path), "security-review", "dry-run", ROOT, self.jobs)

    def owner_deploy_line(self, route, path):
        """`deploy` with no parent deploy request: its owner completion with the cycle's deploy record."""
        record = self.cycle_output(route) / "deploy-record.json"
        return (f"complete deploy yourself: `{W.inline_complete_command('deploy', str(record), path)}` "
                f"(after you have done this stage's work and written {record})")

    def running_parent_deploy(self, route, path, record, jobs):
        """A parent deploy request beside `jobs` whose parent deploy is still running; the request and its line."""
        request, handback = self.deploy_request(route, jobs)
        value = {"schema": "ship-parent-deploy/v1", "jobs": str(Path(jobs).resolve()), "route_id": route["route_id"],
                 "route_hash": route["route_hash"], "route_file": str(path.resolve()), "node_id": "deploy",
                 "deploy_record": str(record.resolve())}
        value["request_digest"] = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        request.parent.mkdir()
        request.write_text(json.dumps(value))
        request.with_name(f"{route['route_id']}.result.json").write_text(
            json.dumps({"state": "running", "request_digest": value["request_digest"]}))
        return request, handback

    def deploy_request(self, route, jobs):
        """Where `ship-parent-deploy prepare` keeps this route's request (beside the registry it used), and the line."""
        request = Path(jobs).resolve().parent / "ship-parent-deploy" / f"{route['route_id']}.json"
        return request, f"complete deploy with the command its parent deploy handback prints (beside {request})"

    def test_deploy_reads_the_parent_deploy_request_beside_the_registry_its_caller_resolved(self):
        route, path = self.compose("autopilot-ship", "default", key="deploy-registry")
        node, owner = self.node(route, "deploy"), self.owner_deploy_line(route, path)
        explicit, inherited = self.jobs, self.base / "inherited" / "jobs.log"
        inherited.parent.mkdir()
        inherited.write_text("")
        ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=str(explicit))
        for node_id in node["depends_on"]:
            ledger.record(node_id, "RUNNING")
            ledger.record(node_id, "STAGE_SUCCEEDED")

        def environment(jobs):
            """The owner's environment with `AGENT_DISPATCH_JOBS` naming `jobs`, or unset for None."""
            env = {k: v for k, v in self.owner_env(route, path).items() if k != "AGENT_DISPATCH_JOBS"}
            return {**env, "AGENT_DISPATCH_JOBS": str(jobs)} if jobs else env

        def next_steps(env, *argv):
            result = subprocess.run([sys.executable, str(ROOT / "utilities/workflow-supervisor.py"), "status", "--route",
                                     str(path), *argv], text=True, capture_output=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout if "--json" not in argv else json.loads(result.stdout)["next_steps"]

        def place(jobs):
            """A parent deploy request beside `jobs` only; its handback line."""
            for registry in (explicit, inherited):
                self.deploy_request(route, registry)[0].unlink(missing_ok=True)
            request, line = self.deploy_request(route, jobs)
            request.parent.mkdir(exist_ok=True)
            request.write_text("{}\n")
            return line
        # Only an explicit registry, none inherited: every surface that prints the step looks beside it.
        handback = place(explicit)
        with mock.patch.dict(os.environ, environment(None), clear=True):
            self.assertEqual(W.human_run_step(route, path, node, explicit), handback)
            args = SimpleNamespace(worker_type="owner", route_file=str(path), route_node=None, jobs_path=str(explicit))
            self.assertEqual(self.step_line(W.owner_route_steps_prompt(args, {"AGENT_ARTIFACT_OUTPUT_DIR": self.output}),
                                            "deploy"), handback)
            self.assertEqual(self.next_ready(route, path, "release-review", "deploy"), [f"Next ready: {handback}"])
            with self.assertRaises(GATES.DispatchContractError) as missing:
                GATES.completion_marker_gate(str(path), "post-deploy-verify", "dry-run", ROOT, explicit)
            self.assertIn(f"deploy is run by the route owner itself: {handback}; then retry this launch",
                          missing.exception.next_action)
            with self.assertRaises(ValueError) as refused:
                F.load_node(path, "deploy", "start", explicit)
            self.assertEqual(str(refused.exception), f"route node deploy is not a dispatched stage; {handback}")
        self.assertIn(f"\nnext step  {handback}\n", next_steps(environment(None), "--jobs", str(explicit)))
        # Only the inherited one: the same request and the same line.
        with mock.patch.dict(os.environ, environment(explicit), clear=True):
            self.assertEqual(W.human_run_step(route, path, node), handback)
        self.assertEqual(next_steps(environment(explicit), "--json"), {"deploy": handback})
        # An explicit registry that differs from the inherited one is the one read, whichever of the two holds a request.
        with mock.patch.dict(os.environ, environment(inherited), clear=True):
            self.assertEqual(W.human_run_step(route, path, node, explicit), handback)
            beside_inherited = place(inherited)
            self.assertEqual(W.human_run_step(route, path, node, explicit), owner)
            self.assertEqual(W.human_run_step(route, path, node), beside_inherited)
        self.assertEqual(next_steps(environment(inherited), "--jobs", str(explicit), "--json"), {"deploy": owner})
        place(explicit)
        self.assertEqual(next_steps(environment(inherited), "--jobs", str(explicit), "--json"), {"deploy": handback})

    def test_the_printed_deploy_completion_runs_as_printed_once_no_parent_deploy_request_holds_it(self):
        route, path = self.compose("autopilot-ship", "default", key="deploy-run")
        node, record = self.node(route, "deploy"), self.cycle_output(route) / "deploy-record.json"
        record.write_text('{"deployed": "fixture"}\n')
        owner_env, completion = self.owner_env(route, path), W.inline_complete_command("deploy", str(record), path)
        # A request beside the owner's registry whose parent deploy is still running: the line is its handback, and the
        # owner completion is refused until the handback's successful result exists.
        request, handback = self.running_parent_deploy(route, path, record, self.jobs)
        self.assertEqual(W.human_run_step(route, path, node, self.jobs), handback)
        held = self.run_printed(completion, owner_env, **{"<one line>": "deployed"})
        self.assertNotEqual(held.returncode, 0, held.stdout)
        self.assertIn("parent-deploy-successful-result-required", held.stdout + held.stderr)
        # With no request the line is the owner completion: it runs as printed and releases post-deploy-verify.
        shutil.rmtree(request.parent)
        line = W.human_run_step(route, path, node, self.jobs, owner=True)
        self.assertEqual(line, self.owner_deploy_line(route, path))
        done = self.run_printed(self.command_in(line), owner_env, **{"<one line>": "deployed"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout.splitlines()[1])["status"], "unregistered-complete")
        GATES.completion_marker_gate(str(path), "post-deploy-verify", "dry-run", ROOT, self.jobs)

    def test_no_printed_deploy_completion_closes_deploy_past_a_parent_deploy_running_beside_the_owners_registry(self):
        route, path = self.compose("autopilot-ship", "default", key="deploy-chosen")
        node, record = self.node(route, "deploy"), self.cycle_output(route) / "deploy-record.json"
        record.write_text('{"deployed": "fixture"}\n')
        chosen = self.base / "chosen" / "jobs.log"
        chosen.parent.mkdir()
        chosen.write_text("")
        # The owner's registry holds a request whose parent deploy still runs; its caller chose a registry with none.
        # `complete --inline` writes the marker where the owner's environment points whatever `--jobs` says, so the
        # line names no `--jobs` (that would check the chosen registry and pass); as printed it is refused.
        self.running_parent_deploy(route, path, record, self.jobs)
        owner_env = self.owner_env(route, path)
        with mock.patch.dict(os.environ, owner_env, clear=True):
            line = W.human_run_step(route, path, node, chosen)
        self.assertEqual(line, self.owner_deploy_line(route, path))
        held = self.run_printed(self.command_in(line), owner_env, **{"<one line>": "deployed"})
        self.assertNotEqual(held.returncode, 0, held.stdout)
        self.assertIn("parent-deploy-successful-result-required", held.stdout + held.stderr)
        with self.assertRaises(GATES.DispatchContractError) as missing:
            GATES.completion_marker_gate(str(path), "post-deploy-verify", "dry-run", ROOT, self.jobs)
        self.assertEqual(missing.exception.reason, "completion-marker-missing")

    def test_status_with_no_registry_reads_the_request_where_complete_checks_it(self):
        """A bundle `AGENT_HOME` with no `AGENT_DISPATCH_JOBS`: status reads its own default registry, while the deploy
        line looks beside the one `compose --start` registers in and `complete` checks (`_compose_default_jobs()`)."""
        route, path = self.compose("autopilot-ship", "default", key="deploy-bundle")
        runtime = self.base / "runtime"
        bundle = runtime / ".harness" / "bundles" / "fixture" / "source"
        bundle.mkdir(parents=True)
        (bundle / "core").symlink_to(ROOT / "core")
        env = {**{k: v for k, v in self.env.items() if k not in {"AGENT_DISPATCH_JOBS", "HARNESS_STATE_ROOT"}},
               "AGENT_HOME": str(bundle), "XDG_STATE_HOME": str(self.base / "state")}
        own = (runtime / ".harness" / "dispatch" / "jobs.log").resolve()  # what status reads here by default
        own.parent.mkdir(parents=True)
        own.write_text("")
        ledger = WS.WorkflowLedger(route["route_id"], route["route_hash"], jobs=str(own))
        for node_id in self.node(route, "deploy")["depends_on"]:
            ledger.record(node_id, "RUNNING")
            ledger.record(node_id, "STAGE_SUCCEEDED")
        request, handback = self.deploy_request(route, self.base / "state" / "hearting" / "dispatch" / "jobs.log")
        request.parent.mkdir(parents=True)
        request.write_text("{}\n")
        result = subprocess.run([sys.executable, str(ROOT / "utilities/workflow-supervisor.py"), "status", "--route",
                                 str(path), "--json"], text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["next_steps"], {"deploy": handback})

    def test_the_receipt_after_a_dispatched_stage_names_the_owner_stage_completion(self):
        route, path = self.compose("autopilot-lab", "eval")
        evidence = self.cycle_output(route) / "bundle-publication.json"
        line = self.step_line(self.route_steps(path), "publish")
        self.assertEqual(line, f"complete publish yourself: `{W.inline_complete_command('publish', str(evidence), path)}` "
                               f"(after you have done this stage's work and written {evidence})")
        self.assertEqual(self.next_ready(route, path, "independent-verify", "publish"), [f"Next ready: {line}"])

    def test_the_parent_session_still_passes_an_attempt_id_and_a_route_file(self):
        ship, ship_path = self.compose("autopilot-ship", "default", key="parent-ship")
        ship_out = self.output
        setup, setup_path = self.compose("autopilot-lab", "setup", key="parent-setup")
        setup_out = self.output
        # A registered reviewer already closed security-review: its marker is the current one.
        node = self.node(ship, "security-review")
        meta = ",".join(["attempt_schema_version=2", "dispatch_depth=2", "transport=headless",
                         "execution_surface=registered-headless", "registered_worker=1",
                         "fallback_hop=same-harness-headless", "attempt_id=att-human-step-reviewer",
                         "worker_type=review", f"route_id={ship['route_id']}", f"route_hash={ship['route_hash']}",
                         "route_node=security-review"])
        with self.jobs.open("a") as handle:
            handle.write("\t".join(["2026-11-27T00:00:00Z", "running", "repo", "worktree", "slug", meta]) + "\n")
        verdict = Path(ship_out) / "reviews" / "security-verdict.json"
        verdict.parent.mkdir(parents=True, exist_ok=True)
        verdict.write_text('{"verdict": "PASS"}\n')
        R.complete_node(ship, node, "security-review", verdict.resolve(), jobs=str(self.jobs),
                        attempt_id="att-human-step-reviewer",
                        review_claim={"kind": "registered-worker", "attempt_id": "att-human-step-reviewer"})
        current = R.completion_dir(ship["route_id"], jobs=self.jobs) / "security-review.json"
        before = current.read_bytes()
        # Without --attempt-id the parent closes nothing, the owner-run stages included.
        for (path, out), node_id in (((ship_path, ship_out), "security-review"), ((ship_path, ship_out), "release-setup"),
                                     ((setup_path, setup_out), "scaffold")):
            with self.subTest(node=node_id):
                evidence = Path(out) / f"{node_id}-parent.md"
                evidence.write_text("fixture\n")
                argv = ["--route", str(path), "--inline", "--node", node_id, "--evidence", str(evidence),
                        "--reason", "parent closes it"]
                implicit = self.complete(*argv, env=self.parent_env())
                self.assertNotEqual(implicit.returncode, 0, implicit.stdout)
                self.assertIn("explicit attempt metadata requires --attempt-id", implicit.stderr)
                if node_id == "security-review":
                    self.assertEqual(current.read_bytes(), before)
                    continue
                explicit = self.complete(*argv, "--attempt-id", f"att-parent-{node_id}", env=self.parent_env())
                self.assertEqual(explicit.returncode, 0, explicit.stderr)
                self.assertEqual(json.loads(explicit.stdout.splitlines()[1]),
                                 {"attempt_id": f"att-parent-{node_id}", "status": "unregistered-complete"})
        # `--route` takes a route file: a bare route id is no file and closes nothing.
        by_id = self.complete("--route", setup["route_id"], "--inline", "--node", "scaffold", "--attempt-id",
                              "att-parent-by-id", "--reason", "parent closes it", env=self.parent_env())
        self.assertNotEqual(by_id.returncode, 0, by_id.stdout)
        self.assertNotIn("att-parent-by-id", by_id.stdout)

    def test_the_parent_line_names_the_attempt_id_it_needs_and_runs_as_printed(self):
        route, path = self.compose("autopilot-ship", "default", key="parent-line")
        parent, attempt = self.parent_env(), f"{route['route_id']}-release-setup-inline"
        owner_line = self.step_line(self.route_steps(path), "release-setup")
        line = json.loads(self.status(path, "--json", env=parent))["next_steps"]["release-setup"]
        argv = shlex.split(self.command_in(line))
        self.assertEqual({flag: argv[argv.index(flag) + 1] for flag in ("--route", "--node", "--attempt-id")},
                         {"--route": str(path), "--node": "release-setup", "--attempt-id": attempt})
        self.assertEqual(("--inline" in argv, "--jobs" in argv), (True, False))
        self.assertIn(f"\nnext step  {line}\n", self.status(path, env=parent))
        with mock.patch.dict(os.environ, parent, clear=True):
            with self.assertRaises(ValueError) as refused:
                F.load_node(path, "release-setup", "start", self.jobs)
            self.assertEqual(str(refused.exception), f"route node release-setup is not a dispatched stage; {line}")
            with self.assertRaises(GATES.DispatchContractError) as missing:
                GATES.completion_marker_gate(str(path), "security-review", "dry-run", ROOT, self.jobs)
            self.assertIn(f"release-setup is run by the route owner itself: {line}", missing.exception.next_action)
            # The lines only the owner reads (its Route steps, its join receipt) keep its form, rendered here too.
            self.assertEqual(self.step_line(self.route_steps(path), "release-setup"), owner_line)
            self.assertEqual(self.next_ready(route, path, "security-review", "release-setup"), [f"Next ready: {owner_line}"])
        # The owner's form is refused in the parent session, as on main; the parent line runs as printed and its
        # marker, where `complete` keeps it for this session, releases the successors behind the caller's registry.
        refused = self.run_printed(self.command_in(owner_line), parent, **{"<one line>": "parent finished setup"})
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("explicit attempt metadata requires --attempt-id", refused.stderr)
        done = self.run_printed(self.command_in(line), parent, **{"<one line>": "parent finished setup"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout.splitlines()[1]), {"attempt_id": attempt, "status": "unregistered-complete"})
        GATES.completion_marker_gate(str(path), "security-review", "dry-run", ROOT, self.jobs)


if __name__ == "__main__":
    unittest.main()
