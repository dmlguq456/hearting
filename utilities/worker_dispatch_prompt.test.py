#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import json
import importlib.util
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import frame_interview as FI
import workflow_state as WS
import worker_bootstrap as WB
import work_intent as WI
import route_plan as RP

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402
def _clean_test_env():
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("AGENT_DISPATCH_", "AGENT_ROUTE_", "AGENT_REVIEW_",
                                  "AGENT_ARTIFACT_", "AGENT_MODEL_GOVERNOR_"))
           and key not in {"AGENT_HOME", "CODEX_HOME"}}
    env["AGENT_HOME"] = str(ROOT)
    return env


ADAPTERS = {
    "codex": (
        ROOT / "adapters/codex/bin/dispatch-headless.py",
        ["--model", "gpt-test", "--reasoning", "low"],
        "codex.prompt.txt",
    ),
    "claude": (
        ROOT / "adapters/claude/bin/dispatch-headless.py",
        ["--model", "claude-test", "--effort", "low"],
        "claude.prompt.txt",
    ),
    "opencode": (
        ROOT / "adapters/opencode/bin/dispatch-headless.py",
        ["--model", "provider/test", "--variant", "low"],
        "opencode.prompt.txt",
    ),
}


class WorkerDispatchPromptTest(unittest.TestCase):
    SPEC_TRANSACTION_WRITE_NOTE = (
        "Outside `artifact_write_scope`, this task authorizes writes to the lock, prior-version copies, "
        "or shared spec only when this command makes them."
    )

    def setUp(self):
        self.parents = []

    def tearDown(self):
        for proc in self.parents:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def test_custom_assignment_is_wrapped_for_every_adapter(self):
        for harness, (wrapper, model, suffix) in ADAPTERS.items():
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                repo.mkdir()
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                subprocess.run(
                    ["git", "-C", str(repo), "config", "user.email", "fixture@example.com"],
                    check=True,
                )
                subprocess.run(
                    ["git", "-C", str(repo), "config", "user.name", "Fixture"],
                    check=True,
                )
                (repo / "x").write_text("x", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo), "add", "x"], check=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
                artifact_root = root / ".agent_reports"
                artifact_root.mkdir()
                logs = root / "logs"
                jobs = root / "jobs.log"
                if harness in {"codex", "claude"}:
                    parent = subprocess.Popen(["sleep", "60"])
                    self.parents.append(parent)
                    start = (Path("/proc") / str(parent.pid) / "stat").read_text().split()[21]
                    jobs.write_text(
                        f"2026-07-23T00:00:00Z\topen\t{repo}\t{repo}\towner\t"
                        "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                        "execution_surface=registered-headless,registered_worker=1,"
                        "fallback_hop=same-harness-headless,worker_type=owner,"
                        f"harness={harness},runtime_sandbox=workspace-write,"
                        f"attempt_id={unique_attempt_id('att-prompt-parent')},pid={parent.pid},pid_start={start}\n"
                    )
                slug = f"{harness}-typed"
                if harness == "opencode":
                    topology = [
                        "--dispatch-depth", "1",
                        "--worker-type", "owner",
                        "--unit", "_kernel/owner",
                        "--assigned-contract", "autopilot-code",
                    ]
                    mode_axes = ["--capability-mode", "dev"]
                    expected_worker_type = "Owner"
                    expected_contract = "autopilot-code"
                else:
                    topology = [
                        "--dispatch-depth", "2",
                        "--parent", "owner",
                        "--worker-type", "stage",
                        "--assigned-contract", "code-test",
                    ]
                    mode_axes = [
                        "--capability-mode", "dev",
                        "--worker-mode", "dev/backend",
                    ]
                    expected_worker_type = "Stage"
                    expected_contract = "code-test"
                command = [
                    sys.executable,
                    str(wrapper),
                    "--register",
                    "--worktree",
                    str(repo),
                    "--slug",
                    slug,
                    "--capability",
                    "autopilot-code",
                    *mode_axes,
                    "--intensity",
                    "standard",
                    *topology,
                    *(
                        [
                            "--parent-harness", harness,
                            "--parent-transport", "headless",
                            "--parent-sandbox", "workspace-write",
                            "--nested-eligibility", "supported",
                            "--eligibility-source", "fixture",
                        ]
                        if harness in {"codex", "claude"}
                        else []
                    ),
                    "--prompt-text",
                    "CUSTOM ASSIGNMENT",
                    "--jobs",
                    str(jobs),
                    "--log-dir",
                    str(logs),
                    *model,
                ]
                env = {
                    **_clean_test_env(),
                    "AGENT_HOME": str(ROOT),
                    "AGENT_ARTIFACT_ROOT": str(artifact_root),
                    "AGENT_ARTIFACT_CYCLE_ID": "cyc-concrete-prompt",
                    "AGENT_ARTIFACT_CYCLE_DIR": str(artifact_root / "campaigns" / "stream" / "current"),
                    "AGENT_ARTIFACT_OUTPUT_DIR": "",
                    "OPENCODE_CONFIG_CONTENT": "{}",
                }
                if harness in {"codex", "claude"}:
                    env["AGENT_DISPATCH_ATTEMPT_ID"] = unique_attempt_id("att-prompt-parent")
                result = subprocess.run(command, text=True, capture_output=True, env=env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                prompts = list(logs.glob(f"{slug}.*.{suffix}"))
                self.assertEqual(len(prompts), 1, prompts)
                prompt = prompts[0].read_text(encoding="utf-8")
                self.assertEqual(prompt.count("# Portable Worker Kernel"), 1)
                self.assertEqual(prompt.count("# Worker Type:"), 1)
                self.assertIn(f"# Worker Type: {expected_worker_type}", prompt)
                self.assertIn(f"- assigned_contract: {expected_contract}", prompt)
                self.assertNotIn("- worker_role:", prompt)
                self.assertIn("CUSTOM ASSIGNMENT", prompt)
                self.assertIn("- artifact_cycle_id: cyc-concrete-prompt", prompt)
                self.assertIn(f"- artifact_output_dir: {artifact_root}/campaigns/stream/current/artifacts", prompt)
                self.assertIn("artifact: <canonical path | ->", prompt)
                self.assertIn("verdict: PASS | FAIL | BLOCKED", prompt)
                self.assertIn("blocker: none | <one line>", prompt)
                self.assertNotIn("Read $AGENT_HOME/adapters/codex/AGENTS.md first", prompt)
                self.assertNotIn("Return a concise report with changed files", prompt)
                if harness in {"codex", "claude"}:
                    # SD-45 guard-identity parity (round_1 finding 4): the
                    # dispatch metadata's guard_session_id must equal the
                    # exact attempt id the wrapper minted for this row — the
                    # same identity embedded in the prompt filename itself —
                    # and the field name/position must match across adapters.
                    prompt_attempt_id = prompts[0].name.split(".")[1]
                    self.assertIn(f"- guard_session_id: {prompt_attempt_id}\n", prompt)
                    self.assertNotIn("- guard_session_id: codex-headless", prompt)
                    self.assertNotIn("codex-headless", prompt)

    def test_three_adapters_leave_progress_bookkeeping_to_runtime(self):
        for harness, (wrapper, model, _suffix) in ADAPTERS.items():
            with self.subTest(harness=harness):
                spec=importlib.util.spec_from_file_location(f"dispatch_{harness}",wrapper)
                module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
                args=module.parser().parse_args([
                    "--worktree","/work/repo","--slug","stage","--capability","autopilot-code",
                    "--capability-mode","dev","--worker-mode","dev/backend",
                    "--unit","dev/backend","--intensity","standard","--dispatch-depth","2",
                    "--parent","owner","--worker-type","stage",
                    "--assigned-contract","code-test","--prompt-text","TASK",*model,
                ])
                args.attempt_id="att-promptheartbeat01";args.route_id="rt-prompt";args.route_node="test"
                args.artifact_root="/artifacts"
                render=module.prompt if harness=="opencode" else module.dispatch_prompt
                prompt,_=render(args)
                self.assertIn("The runtime observes tool progress",prompt)
                self.assertIn("No per-tool heartbeat command is required",prompt)
                self.assertNotIn("--phase analysis",prompt)
                self.assertNotIn("Stage progress contract",prompt)
                self.assertIn("TASK",prompt)


    def test_completion_scope_and_original_request_reach_all_adapter_prompts(self):
        for harness, (wrapper, model, _suffix) in ADAPTERS.items():
            spec = importlib.util.spec_from_file_location("completion_" + harness, wrapper)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            for worker_type, intensity, depth, unit in (
                ("owner", "quick", "1", "_kernel/owner"),
                ("stage", "standard", "2", "dev/backend"),
            ):
                for endpoint in ("complete", "report"):
                    for with_done_when in (False, True):
                        with self.subTest(harness=harness, worker_type=worker_type,
                                          endpoint=endpoint, done_when=with_done_when), \
                                tempfile.TemporaryDirectory() as tmp:
                            root = Path(tmp)
                            node_id = "one-shot" if worker_type == "owner" else "execute"
                            output_dir = root / "cycle" / "artifacts"
                            output_dir.mkdir(parents=True)
                            route = {
                                "route_id": "rt-prompt-completion",
                                "cwd": str(root),
                                "artifact_root": str(root / "reports"),
                                "nodes": [{
                                    "id": node_id, "unit": unit, "worker_type": worker_type,
                                    "outputs": ["dev_logs/result.md"],
                                    "write_scope": ["source/**", "dev_logs/**"],
                                }],
                            }
                            route_file = root / "route.json"
                            route_file.write_text(json.dumps(route), encoding="utf-8")
                            task = ("Original request: O1 calculate and record the first result; "
                                    "O2 calculate every group total; O3 inspect every named file "
                                    f"and report all results. Execution scope: {endpoint}.")
                            axes = ["--worktree", str(root), "--slug", "completion",
                                    "--capability", "autopilot-code", "--capability-mode", "dev",
                                    "--intensity", intensity, "--dispatch-depth", depth,
                                    "--worker-type", worker_type, "--unit", unit,
                                    "--prompt-text", task, "--jobs", str(root / "jobs.log"), *model]
                            args = module.parser().parse_args(axes)
                            args.route_file = str(route_file)
                            args.route_node = node_id
                            args.artifact_root = str(root / "reports")
                            args.agent_home = module.resolve_agent_home()
                            render = module.prompt if harness == "opencode" else module.dispatch_prompt
                            plan = ("Plan for this leg (approved in the frame interview):\n"
                                    "Done when (sealed ids, in this order):\n- fixture: retain optional plan duties\n\n") \
                                if with_done_when else ""
                            # Exercise both optional plan shapes at the existing rendering seam.
                            with mock.patch.object(WB, "plan_leg_prompt", return_value=plan), \
                                    mock.patch.dict(os.environ, {"AGENT_ARTIFACT_OUTPUT_DIR": str(output_dir)}):
                                prompt, _ = render(args)
                            self.assertIn(task, prompt)
                            self.assertIn(WB.worker_terminal_contract(ROOT), prompt)
                            self.assertIn("Completion precedence:", prompt)
                            self.assertIn("approved endpoint and this node's assigned scope", prompt)
                            self.assertIn("Stop at an approved report endpoint", prompt)
                            self.assertIn("outputs=[", prompt)
                            self.assertIn(str(output_dir / "dev_logs" / "result.md"), prompt)
                            self.assertEqual("Done when (sealed ids" in prompt, with_done_when)
                            if endpoint == "report":
                                self.assertIn("Execution scope: report.", prompt)
                                self.assertIn("bounded stage completes only its assigned portion", prompt)

    def test_standard_owner_adapters_render_only_the_sealed_bound_plan(self):
        parallel = [f"approved slice {index:02d}" for index in range(16)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact_root = root / "reports"
            artifact_root.mkdir()
            record_path = artifact_root / "route-decision.json"
            selected = {"summary": "approved", "legs": [{
                "capability": "autopilot-code", "mode": "dev", "shape": "staged",
                "graph": ["plan", "execute", "test", "report"],
                "done_when": [{"id": "d1", "text": "first approved result"},
                              {"id": "d2", "text": "second approved result"}],
                "verify": "run the selected suites", "parallel": parallel,
            }]}
            unselected = {"summary": "unselected", "legs": [{
                "capability": "unused", "shape": "direct", "parallel": ["UNSELECTED SOURCE SENTINEL"]
            }]}
            decision = RP.build_decision(
                frame_route={"route_id": "rt-bound-plan", "route_hash": "sha256:" + "a" * 64,
                             "cycle_id": "cyc_" + "b" * 32},
                selected="approved option", reason="", briefs=[], intent={}, proposal=selected,
                proposals=[{"proposal": selected, "brief_path": "shards/frame/direction-brief.md"},
                           {"proposal": unselected, "brief_path": "shards/frame-alternative/direction-brief.md",
                            "source": "UNSELECTED RAW SOURCE SENTINEL"}],
                approvals={}, first_leg_compose={},
            )
            record_path.write_bytes(RP.render(RP.build_record(decision)))
            sealed = RP.read_route_plan(f"{record_path}#0", artifact_root)
            route = {"route_id": "rt-bound-plan", "route_hash": "sha256:" + "c" * 64,
                     "artifact_root": str(artifact_root), "route_plan": RP.sealed_form(sealed), "nodes": []}
            route_path = root / "bound-route.json"
            route_path.write_text(json.dumps(route), encoding="utf-8")
            task = "Assign the approved route work."

            for harness, (wrapper, model, _suffix) in ADAPTERS.items():
                with self.subTest(harness=harness):
                    spec = importlib.util.spec_from_file_location("owner_plan_" + harness, wrapper)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    axes = ["--worktree", str(root), "--slug", "owner-plan", "--capability", "autopilot-code",
                            "--capability-mode", "dev", "--intensity", "standard", "--dispatch-depth", "1",
                            "--worker-type", "owner", "--unit", "_kernel/owner", "--prompt-text", task,
                            "--jobs", str(root / "missing-jobs.log"), *model]
                    args = module.parser().parse_args(axes)
                    args.route_file = None
                    args.route_node = None
                    args.artifact_root = str(artifact_root)
                    args.agent_home = module.resolve_agent_home()
                    args.owner_route_binding = SimpleNamespace(
                        route_file=str(route_path), route_id=route["route_id"], route_hash=route["route_hash"])
                    render = module.prompt if harness == "opencode" else module.dispatch_prompt
                    prompt, _ = render(args)
                    self.assertEqual(prompt.count("Plan for this leg (approved in the frame interview; base the verdict on it):"), 1)
                    self.assertIn("- d1: first approved result", prompt)
                    self.assertIn("- d2: second approved result", prompt)
                    self.assertIn("Verify: run the selected suites", prompt)
                    self.assertIn("Approved slices: use these when assigning workers or permitted sub-sessions", prompt)
                    positions = [prompt.index(item) for item in parallel]
                    self.assertEqual(positions, sorted(positions))
                    self.assertIn(parallel[-1], prompt)
                    self.assertNotIn("UNSELECTED SOURCE SENTINEL", prompt)
                    self.assertNotIn("UNSELECTED RAW SOURCE SENTINEL", prompt)
                    self.assertNotIn("items.json", prompt)

            no_plan_route = {"route_id": "rt-no-plan", "route_hash": "sha256:" + "d" * 64,
                             "artifact_root": str(artifact_root), "nodes": []}
            no_plan_path = root / "no-plan-route.json"
            no_plan_path.write_text(json.dumps(no_plan_route), encoding="utf-8")
            binding = SimpleNamespace(route_file=str(no_plan_path), route_id=no_plan_route["route_id"],
                                      route_hash=no_plan_route["route_hash"])
            bound_owner = SimpleNamespace(worker_type="owner", route_file=None, route_node=None,
                                          owner_route_binding=binding)
            no_binding_owner = SimpleNamespace(worker_type="owner", route_file=None, route_node=None,
                                               owner_route_binding=None)
            expected = ("Assignment:\nTASK\n\n" + WB.completion_scope_prompt() + WB.owner_route_steps_prompt(bound_owner, {})
                        + WB.owner_gate_prompt(bound_owner)
                        + WB.owner_inline_marker_prompt(bound_owner) + WB.owner_close_prompt(bound_owner))
            self.assertEqual(WB.assignment_prompt(bound_owner, "TASK", {}), expected)
            self.assertEqual(WB.assignment_prompt(no_binding_owner, "TASK", {}),
                             "Assignment:\nTASK\n\n" + WB.completion_scope_prompt())
            stage_with_binding = SimpleNamespace(worker_type="stage", route_file=None, route_node=None,
                                                 owner_route_binding=SimpleNamespace(route_file=str(route_path)))
            self.assertEqual(WB.assignment_prompt(stage_with_binding, "TASK", {}),
                             "Assignment:\nTASK\n\n" + WB.completion_scope_prompt())


    def test_owner_adapters_render_one_route_steps_block_with_the_exact_first_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route = {"route_id": "rt-steps-adapters", "route_hash": "sha256:" + "e" * 64,
                     "artifact_root": str(root / "reports"), "human_gates": [], "human_gate_bindings": [],
                     "nodes": [
                         {"id": "plan", "kind": "pipeline-stage", "depends_on": [], "inputs": ["task"],
                          "outputs": ["plan.md", "checklist.md"], "dispatch_depth": 2},
                         {"id": "test", "kind": "pipeline-stage", "depends_on": ["plan"], "inputs": ["plan.md"],
                          "outputs": ["test_logs/**"], "dispatch_depth": 2}]}
            route_path = root / "steps-route.json"
            route_path.write_text(json.dumps(route), encoding="utf-8")
            od = root / "reports" / "cycle" / "artifacts"
            blocks = {}
            for harness, (wrapper, model, _suffix) in ADAPTERS.items():
                with self.subTest(harness=harness):
                    spec = importlib.util.spec_from_file_location("owner_steps_" + harness, wrapper)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    args = module.parser().parse_args([
                        "--worktree", str(root), "--slug", "owner-steps", "--capability", "autopilot-code",
                        "--capability-mode", "dev", "--intensity", "standard", "--dispatch-depth", "1",
                        "--worker-type", "owner", "--unit", "_kernel/owner", "--prompt-text", "TASK",
                        "--jobs", str(root / "missing-jobs.log"), *model])
                    args.route_file = None
                    args.route_node = None
                    args.artifact_root = str(root / "reports")
                    args.agent_home = module.resolve_agent_home()
                    args.owner_route_binding = SimpleNamespace(
                        route_file=str(route_path), route_id=route["route_id"], route_hash=route["route_hash"])
                    render = module.prompt if harness == "opencode" else module.dispatch_prompt
                    with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_OUTPUT_DIR": str(od)}):
                        prompt, _ = render(args)
                    self.assertEqual(prompt.count("Route steps (sealed route rt-steps-adapters"), 1)
                    self.assertEqual(prompt.count(f"--route {route_path} --node plan --start"), 1)
                    self.assertIn(f"Outputs under {od}/:", prompt)
                    self.assertIn("Entry gate: none sealed", prompt)
                    self.assertIn("Route steps and the latest receipt print", prompt)
                    self.assertIn("capabilities/autopilot-code/references/owner-execution.md", prompt)
                    self.assertIn(f"--route {route_path} --node test --start", prompt)
                    blocks[harness] = prompt[prompt.index("Route steps (sealed route"):].split("\n\n")[0]
            self.assertEqual(len(set(blocks.values())), 1)


    def test_a_one_shot_owner_without_steps_is_told_it_has_started_and_what_the_limit_covers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            node = {"id": "one-shot", "kind": "capability-owner", "unit": "_kernel/owner", "terminal": True,
                    "dispatch_depth": 1, "depends_on": [], "outputs": [], "write_scope": ["designs/**"]}
            route = {"route_id": "rt-one-shot-adapters", "route_hash": "sha256:" + "a" * 64,
                     "artifact_root": str(root / "reports"), "cwd": str(root), "capability": "autopilot-design",
                     "effective_intensity": "quick", "human_gates": [], "human_gate_bindings": [], "nodes": [node]}
            route_path = root / "one-shot-route.json"
            route_path.write_text(json.dumps(route), encoding="utf-8")
            output = str(root / "reports" / "c" / "artifacts")
            blocks = {}
            for harness, (wrapper, model, _suffix) in ADAPTERS.items():
                with self.subTest(harness=harness):
                    spec = importlib.util.spec_from_file_location("owner_one_shot_" + harness, wrapper)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    args = module.parser().parse_args([
                        "--worktree", str(root), "--slug", "owner-one-shot", "--capability", "autopilot-design",
                        "--capability-mode", "default", "--intensity", "quick", "--dispatch-depth", "1",
                        "--worker-type", "owner", "--unit", "_kernel/owner", "--prompt-text", "TASK",
                        "--jobs", str(root / "missing-jobs.log"), *model])
                    args.route_file = None
                    args.route_node = None
                    args.artifact_root = str(root / "reports")
                    args.agent_home = module.resolve_agent_home()
                    args.owner_route_binding = SimpleNamespace(
                        route_file=str(route_path), route_id=route["route_id"], route_hash=route["route_hash"])
                    render = module.prompt if harness == "opencode" else module.dispatch_prompt
                    with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_OUTPUT_DIR": output}):
                        prompt, _ = render(args)
                    self.assertIn("Run only the runtime commands your Route steps and the latest receipt print", prompt)
                    self.assertEqual(prompt.count("has already started and this session does it: there is no "
                                                  "start command for it"), 1)
                    self.assertIn(f"artifacts go under `{output}/`", prompt)
                    self.assertIn("Reading, editing, drawing and checking your work are not runtime commands", prompt)
                    blocks[harness] = prompt[prompt.index("Your work on this route"):].split("\n\n")[0]
            self.assertEqual(len(set(blocks.values())), 1)

    def test_no_owner_read_tells_a_registered_owner_to_begin_its_own_cycle(self):
        for path in sorted((ROOT / "capabilities").glob("*/references/owner-execution.md")):
            with self.subTest(path=path.parts[-3]):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("artifact_producer.py begin", text)
                self.assertIn("Run only the runtime commands", text)

    def test_owner_adapters_print_one_spec_transaction_command_for_a_lone_owner_prd_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route = {"route_id": "rt-spec-adapters", "route_hash": "sha256:" + "f" * 64,
                     "artifact_root": str(root / "reports"), "cwd": str(root),
                     "human_gates": [], "human_gate_bindings": [],
                     "nodes": [{"id": "prd-transaction", "kind": "capability-owner", "unit": "_kernel/owner",
                                "terminal": True, "dispatch_depth": 1, "depends_on": [],
                                "completion_gate": "spec-atomic-transaction", "outputs": ["spec/prd.md"],
                                "write_scope": ["spec/prd.md", "spec/_internal/versions/**"]}]}
            route_path = root / "spec-route.json"
            route_path.write_text(json.dumps(route), encoding="utf-8")
            blocks = {}
            for harness, (wrapper, model, _suffix) in ADAPTERS.items():
                with self.subTest(harness=harness):
                    spec = importlib.util.spec_from_file_location("owner_spec_steps_" + harness, wrapper)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    args = module.parser().parse_args([
                        "--worktree", str(root), "--slug", "owner-spec", "--capability", "autopilot-spec",
                        "--capability-mode", "update", "--intensity", "quick", "--dispatch-depth", "1",
                        "--worker-type", "owner", "--unit", "_kernel/owner", "--prompt-text", "TASK",
                        "--jobs", str(root / "missing-jobs.log"), *model])
                    args.route_file = None
                    args.route_node = None
                    args.artifact_root = str(root / "reports")
                    args.agent_home = module.resolve_agent_home()
                    args.owner_route_binding = SimpleNamespace(
                        route_file=str(route_path), route_id=route["route_id"], route_hash=route["route_hash"])
                    render = module.prompt if harness == "opencode" else module.dispatch_prompt
                    with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_OUTPUT_DIR": str(root / "reports" / "c")}):
                        prompt, _ = render(args)
                    self.assertEqual(prompt.count("Route steps (sealed route rt-spec-adapters"), 1)
                    self.assertEqual(prompt.count(f"--route {route_path} --node prd-transaction -- <apply command>"), 1)
                    self.assertIn("spec-transaction.py run --artifact-root", prompt)
                    self.assertEqual(prompt.count(self.SPEC_TRANSACTION_WRITE_NOTE), 1)
                    blocks[harness] = prompt[prompt.index("Route steps (sealed route"):].split("\n\n")[0]
            self.assertEqual(len(set(blocks.values())), 1)

    def test_solo_code_owner_gets_one_spec_command_before_any_review_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp) / "linked worktree"
            worktree.mkdir()
            artifact = Path(tmp) / "artifact root"
            artifact.mkdir()
            for intensity in ("quick", "standard", "strong"):
                for verdict in (None, "spec-significant: player behavior"):
                    with self.subTest(intensity=intensity, verdict=verdict):
                        route = FORM.R.compose_route(
                            capability="autopilot-code", capability_mode="dev", shape="solo", graph=None,
                            intensity=intensity, slug="spec-command", cwd=worktree, artifact_root=artifact,
                            spec_read="fixture", drift_verdict=verdict, unassigned=True,
                            registered_headless_evidence=FORM.T.registered_headless(),
                            dispatch_evidence={"tuples": [dict(FORM.T.nested("claude", "codex"),
                                                              checked_worktree=str(worktree))]},
                            work_request={"text": "Change one player behavior", "owner_harness": None})
                        node = next(row for row in route["nodes"] if row["id"] == "one-shot")
                        self.assertIn("spec/**", node["write_scope"])
                        route_file = artifact / ".runtime" / "routes" / (route["route_id"] + ".json")
                        route_file.parent.mkdir(parents=True, exist_ok=True)
                        route_file.write_text(json.dumps(route), encoding="utf-8")
                        commands = set()
                        for harness, (wrapper, model, _) in ADAPTERS.items():
                            with self.subTest(harness=harness):
                                spec = importlib.util.spec_from_file_location(f"code_spec_steps_{harness}", wrapper)
                                module = importlib.util.module_from_spec(spec)
                                spec.loader.exec_module(module)
                                args = module.parser().parse_args([
                                    "--worktree", str(worktree), "--slug", "spec-command", "--capability", "autopilot-code",
                                    "--capability-mode", "dev", "--intensity", intensity, "--dispatch-depth", "1",
                                    "--worker-type", "owner", "--unit", "_kernel/owner", "--prompt-text", "TASK",
                                    "--jobs", str(Path(tmp) / "jobs.log"), *model])
                                args.artifact_root = str(artifact)
                                args.owner_route_binding = SimpleNamespace(route_file=str(route_file),
                                                                            route_id=route["route_id"],
                                                                            route_hash=route["route_hash"])
                                renderer = module.prompt if harness == "opencode" else module.dispatch_prompt
                                with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_OUTPUT_DIR": str(artifact / "artifacts")}):
                                    prompt, _ = renderer(args)
                                printed = re.findall(r"`(python3 [^`]*spec-transaction\.py run [^`]+)`", prompt)
                                self.assertEqual(len(printed), 1, "expected one transaction command in the owner prompt")
                                command = printed[0]
                                commands.add(command)
                                self.assertEqual(shlex.split(command.removesuffix(" <apply command>"))[3:],
                                                 ["--artifact-root", str(artifact), "--worktree", str(worktree),
                                                  "--route", str(route_file), "--node", "one-shot", "--"])
                                self.assertTrue(command.endswith("-- <apply command>"))
                                instruction = next(line for line in prompt.splitlines() if command in line)
                                self.assertIn("within-spec work or an explicit user deferral", instruction)
                                self.assertIn("before implementation", instruction)
                                self.assertTrue(instruction.endswith(self.SPEC_TRANSACTION_WRITE_NOTE), instruction)
                                if intensity != "quick":
                                    start = WB.route_start_command(route_file, "impl-review")
                                    self.assertEqual(prompt.count(start), 1)
                                    self.assertLess(prompt.index(command), prompt.index(start))
                        self.assertEqual(len(commands), 1)

    def rendered(self, harness, route, route_file, worktree, artifact, *, worker_type="owner", node=None, **attrs):
        """The real first instruction `harness` gives a supervised owner of `route`, or the worker of its `node`."""
        wrapper, model, _ = ADAPTERS[harness]
        spec = importlib.util.spec_from_file_location(f"rendered_prompt_{harness}", wrapper)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        args = module.parser().parse_args([
            "--worktree", str(worktree), "--slug", "rendered", "--capability", "autopilot-code",
            "--capability-mode", "dev", "--intensity", route["effective_intensity"],
            "--dispatch-depth", "1" if worker_type == "owner" else "2", "--worker-type", worker_type,
            "--unit", "_kernel/owner" if node is None else node["unit"], "--prompt-text", "TASK",
            "--jobs", str(artifact / "jobs.log"), *model])
        args.artifact_root = str(artifact)
        args.agent_home = module.resolve_agent_home()
        if node is None:
            args.owner_route_binding = SimpleNamespace(route_file=str(route_file), route_id=route["route_id"],
                                                       route_hash=route["route_hash"])
            args.resolved_completion_delivery = (
                "app-server-supervised" if harness == "codex" else "session-resume-supervised")
        else:
            args.route_file, args.route_id, args.route_node = str(route_file), route["route_id"], node["id"]
            args.completion_gate = node["completion_gate"]
        for name, value in attrs.items():
            setattr(args, name, value)
        render = module.prompt if harness == "opencode" else module.dispatch_prompt
        # A stage reads its cycle from its owner's binding, which this fixture leaves unbound.
        cycle = {"AGENT_ARTIFACT_OUTPUT_DIR": str(artifact / "artifacts")} if node is None else {}
        with mock.patch.dict(os.environ, cycle):
            return render(args)[0]

    def code_route(self, base, *, shape, intensity):
        worktree, artifact = base / "work tree", base / "artifact root"
        worktree.mkdir(exist_ok=True)
        artifact.mkdir(exist_ok=True)
        route = FORM.R.compose_route(
            capability="autopilot-code", capability_mode="dev", shape=shape, graph=None, intensity=intensity,
            slug="rendered", cwd=worktree, artifact_root=artifact, spec_read="fixture", unassigned=True,
            registered_headless_evidence=FORM.T.registered_headless(),
            dispatch_evidence={"tuples": [dict(FORM.T.nested("claude", "codex"), checked_worktree=str(worktree))]},
            work_request={"text": "Change one player behavior", "owner_harness": None})
        route_file = artifact / ".runtime" / "routes" / (route["route_id"] + ".json")
        route_file.parent.mkdir(parents=True, exist_ok=True)
        route_file.write_text(json.dumps(route), encoding="utf-8")
        return route, route_file, worktree, artifact

    BATCH_FIRST = "Runtime-owned completion join: launch the current batch through its checked dispatch surface. "
    WORK_FIRST = "Runtime-owned completion join: make, check and commit the work yourself first, and only then start "

    def test_a_solo_owner_is_told_to_work_before_its_review_and_a_team_owner_to_start_its_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            for intensity in ("standard", "strong"):
                solo = self.code_route(Path(tmp), shape="solo", intensity=intensity)
                team = self.code_route(Path(tmp), shape="team", intensity=intensity)
                for harness in ADAPTERS:
                    with self.subTest(harness=harness, intensity=intensity):
                        prompt = self.rendered(harness, *solo)
                        # the review is held until the commit, so nothing may ask for a batch before it
                        self.assertRegex(prompt, r"Do not start the reviews? before your work is committed\.")
                        self.assertNotIn("launch the current batch", prompt)
                        team_prompt = self.rendered(harness, *team)
                        self.assertNotIn("before your work is committed", team_prompt)
                        self.assertNotIn("make, check and commit the work yourself first", team_prompt)
                        if harness == "opencode":  # its owner has never had this opening paragraph
                            self.assertNotIn("Runtime-owned completion join:", prompt + team_prompt)
                            continue
                        self.assertTrue(prompt.startswith(self.WORK_FIRST), prompt[:200])
                        self.assertTrue(team_prompt.startswith(self.BATCH_FIRST), team_prompt[:200])
                        # past that first sentence the two owners read the same join rules
                        rules = [text[:text.index("\n\n")].partition("A start receipt proves")[2]
                                 for text in (prompt, team_prompt)]
                        self.assertTrue(rules[0])
                        self.assertEqual(rules[0], rules[1])

    def test_the_execute_stage_gets_its_own_complete_spec_command_and_no_other_worker_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            route, route_file, worktree, artifact = self.code_route(Path(tmp), shape="team", intensity="standard")
            nodes = {node["id"]: node for node in route["nodes"]}
            printed_by = {}
            for harness in ADAPTERS:
                def commands(**kw):
                    prompt = self.rendered(harness, route, route_file, worktree, artifact, **kw)
                    printed = re.findall(r"`(python3 [^`]*spec-transaction\.py run [^`]+)`", prompt)
                    self.assertEqual(prompt.count(self.SPEC_TRANSACTION_WRITE_NOTE), len(printed))
                    return prompt, printed
                with self.subTest(harness=harness):
                    prompt, printed = commands(worker_type="stage", node=nodes["execute"])
                    self.assertEqual(len(printed), 1, "expected one transaction command in the execute assignment")
                    printed_by[harness] = printed[0]
                    argv = shlex.split(printed[0].removesuffix(" <apply command>"))
                    self.assertTrue(Path(argv[1]).is_file())
                    self.assertEqual(argv[2:], ["run", "--artifact-root", str(artifact), "--worktree", str(worktree),
                                                "--route", str(route_file), "--node", "execute", "--"])
                    line = next(row for row in prompt.splitlines() if printed[0] in row)
                    for phrase in ("this stage's own step", "within-spec work or an explicit user deferral",
                                   "before implementation", "--spec-root <component folder>"):
                        self.assertIn(phrase, line)
                    # a slice holds no stage authority, and no other stage is sealed to write the spec
                    for authority in ({"subsession_id": "slice-1"}, {"stage_authority": 0}):
                        self.assertEqual(WB.stage_spec_transaction_prompt(SimpleNamespace(
                            worker_type="stage", route_file=str(route_file), route_node="execute",
                            worktree=str(worktree), **authority), route), "")
                    for name in ("plan", "test", "report"):
                        self.assertEqual(commands(worker_type="stage", node=nodes[name])[1], [], name)
                    self.assertEqual(commands(worker_type="review", node=nodes["impl-review"])[1], [])
                    # the team owner's own instruction is unchanged: the stage has the command
                    self.assertEqual(commands()[1], [])
            self.assertEqual(len(set(printed_by.values())), 1)

    def test_compose_leaves_an_unsupplied_drift_judgment_to_owner_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            for verdict in (None, "within-spec", "spec-significant: reviewer judgment"):
                with self.subTest(verdict=verdict):
                    route = FORM.R.compose_route(
                        capability="autopilot-code", capability_mode="dev", shape="solo", graph=None,
                        slug="drift-default", cwd=tmp, artifact_root=Path(tmp) / "reports",
                        spec_read="fixture", drift_verdict=verdict, unassigned=True,
                        registered_headless_evidence=FORM.T.registered_headless())
                    self.assertEqual(route["tracked_gate_evidence"]["drift_verdict"],
                                     verdict or "pending: owner preflight determines spec significance")


class FrameAssignmentPromptTest(unittest.TestCase):
    def test_real_adapter_prompts_distinguish_goal_report_from_current_frame_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route = root / "route.json"
            route.write_text(json.dumps({"nodes":[{"id":"frame-alternative",
                "outputs":["shards/frame-alternative/direction-brief.md"]}]}))
            for harness, (wrapper, model, _) in ADAPTERS.items():
                with self.subTest(harness=harness), mock.patch.dict(os.environ,
                        {"AGENT_ARTIFACT_OUTPUT_DIR":str(root / "artifacts")}):
                    spec = importlib.util.spec_from_file_location("frame_assignment_"+harness, wrapper)
                    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
                    args = module.parser().parse_args(["--worktree",str(root),"--slug","frame-task",
                        "--capability","autopilot-code","--capability-mode","dev","--worker-mode","plan/frame",
                        "--worker-type","frame","--unit","plan/frame","--intensity","standard",
                        "--dispatch-depth","1","--prompt-text","Write the final task results to final_report.md.",*model])
                    args.artifact_root=str(root);args.route_file=str(route);args.route_node="frame-alternative"
                    args.route_id="rt-frame"
                    # SD-156: `dispatch_prompt`/`prompt` now call
                    # `diff_attribution_prompt`, which reads `args.agent_home` --
                    # `main()` sets this post-parse in real operation
                    # (`args.agent_home = resolve_agent_home()`); this fixture
                    # calls the prompt builder directly, so it must set it too.
                    args.agent_home=module.resolve_agent_home()
                    render=module.prompt if harness=="opencode" else module.dispatch_prompt
                    text,_=render(args)
                    self.assertIn("User goal to analyze (the later owner's task)",text)
                    self.assertIn("final_report.md",text)
                    self.assertIn(str(root / "artifacts/shards/frame-alternative/direction-brief.md"),text)
                    self.assertNotIn("Assignment:\nWrite the final task results",text)
                    self.assertIn("only its own declared brief",text)
                    self.assertEqual(args.assigned_contract,"plan/frame")
                    self.assertIn("frame unit contract is already included",text)
                    self.assertNotIn("Read only the assigned autopilot-code",text)
                    self.assertNotIn("Read only the exposed autopilot-code",text)
                    self.assertNotIn("skills/autopilot-code/SKILL.md",text)

    def test_legacy_frame_keeps_its_path_and_nonframe_assignment_gets_completion_precedence(self):
        frame=WB.assignment_prompt(SimpleNamespace(worker_type="frame"),"Analyze this work; output /tmp/brief.md",{})
        self.assertIn("/tmp/brief.md",frame)
        for kind in ("owner","stage","review","support"):
            text = WB.assignment_prompt(SimpleNamespace(worker_type=kind),"TASK",{})
            self.assertTrue(text.startswith("Assignment:\nTASK\n\nCompletion precedence:"))
            self.assertIn("approved endpoint and this node's assigned scope", text)


class ReleasedTaskPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "canonical" / "jobs.log"
        self.jobs.parent.mkdir()
        self.jobs.touch()
        self.route_id = "rt-released-context"
        self.interview = self.root / "issued-cycle" / "interview.json"
        self.interview.parent.mkdir()
        self.value = {
            "schema": FI.SCHEMA, "route_id": self.route_id, "round": 1,
            "understanding": "Run only sum([1,2]) and record the observed result.",
            "brief": {"constraints": "No source edits or repository audit."},
            "questions": [{"id": "record-failure", "topic": "Evidence",
                "question": "Which observations should be recorded?",
                "options": [{"label": "Both", "means": "Record the alias failure and python3 success."},
                            {"label": "Success", "means": "Record the successful command."}],
                "recommended": 0}],
        }
        self.interview.write_text(json.dumps(self.value))
        self.answers = FI.answers_template(self.value)
        self.answers["actor_kind"] = "user"
        self.answers["understanding_confirmed"] = True
        self.answers["answers"]["record-failure"] = {"choice": 0, "note": "Keep the failure."}
        self.ledger = WS.WorkflowLedger(self.route_id, jobs=self.jobs)
        self.ledger.root.mkdir(parents=True)
        self.raised = {"at": "2026-09-11T11:00:00Z", "workflow_state": "BLOCKED_HUMAN_GATE",
            "evidence": {"gate": "frame-review", "artifact": str(self.interview),
                         "interview": True, "questions": 1}}
        self.released = {"at": "2026-09-11T11:01:00Z", "workflow_state": "READY",
            "evidence": {"released_gate": "frame-review", "decision": "proceed",
                         "answers": self.answers}}
        self.write_journal(self.raised, self.released)

    def write_journal(self, *entries):
        self.ledger.journal_path.write_text("".join(json.dumps(e) + "\n" for e in entries))

    def args(self, **overrides):
        return SimpleNamespace(**{"worker_type": "stage", "route_id": self.route_id,
                                  "jobs": self.jobs, **overrides})

    def test_legacy_context_uses_only_recorded_actor_and_does_not_rewrite_history(self):
        legacy = dict(self.answers)
        del legacy["actor_kind"]
        for kind in ("user", "supervisor", None):
            with self.subTest(kind=kind):
                released = {**self.released, "evidence": {**self.released["evidence"], "answers": legacy,
                                                         "actor_kind": kind}}
                self.write_journal(self.raised, released)
                before = self.ledger.journal_path.read_bytes()
                context = WB.released_task_prompt(self.args())
                self.assertIn("actor_kind: " + (kind or "unknown"), context)
                self.assertIn("The recorded scope and decisions below govern this work.", context)
                self.assertIn("role and intensity defaults neither expand nor shrink it", context)
                self.assertIn("Quick examples and concise reporting are procedure defaults", context)
                self.assertNotIn("The recorded user scope", context)
                self.assertEqual(self.ledger.journal_path.read_bytes(), before)
                self.assertNotIn("actor_kind", legacy)
                if kind != "user":
                    self.assertNotIn("User's note", context)

    def test_no_plan_stage_or_intent_copy_needed_in_all_three_adapters(self):
        for harness, (wrapper, model, _suffix) in ADAPTERS.items():
            spec = importlib.util.spec_from_file_location("context_" + harness, wrapper)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            for worker_type, unit, depth in (("owner", "_kernel/owner", "1"),
                                             ("stage", "qa/test", "2"),
                                             ("review", "qa/code-review", "2")):
                with self.subTest(harness=harness, worker_type=worker_type):
                    args = module.parser().parse_args([
                        "--worktree", str(self.root), "--slug", "context", "--capability", "autopilot-code",
                        "--capability-mode", "dev", "--intensity", "standard", "--dispatch-depth", depth,
                        "--worker-type", worker_type, "--unit", unit, "--jobs", str(self.jobs), *model])
                    args.attempt_id = "att-context"
                    args.route_id = None if worker_type == "owner" else self.route_id
                    if worker_type == "owner":
                        args.owner_route_binding = SimpleNamespace(route_id=self.route_id, route_file="/issued/route.json")
                    args.artifact_root = str(self.root)
                    render = module.prompt if harness == "opencode" else module.dispatch_prompt
                    for custom in (None, "Run the assigned stage with this extra detail."):
                        args.prompt_text = custom
                        # A different ambient cycle must never supply the task.
                        with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_OUTPUT_DIR": "/wrong-cycle/artifacts"}):
                            prompt, _ = render(args)
                        self.assertIn("Run only sum([1,2])", prompt)
                        self.assertIn("Record the alias failure and python3 success.", prompt)
                        self.assertIn("record-failure", prompt)
                        self.assertIn("No source edits or repository audit.", prompt)
                        if custom:
                            self.assertIn(custom, prompt)
                        self.assertFalse((self.interview.parent / "intent.md").exists())

    def test_latest_raise_drops_old_answers_and_frame_remains_independent(self):
        self.assertEqual(WB.released_task_prompt(self.args(worker_type="frame")), "")
        self.write_journal(self.raised, self.released, self.raised)
        self.assertEqual(WB.released_task_prompt(self.args()), "")
        self.write_journal(self.raised)
        self.assertEqual(WB.released_task_prompt(self.args()), "")

    def test_legacy_route_does_not_inherit_another_routes_context(self):
        self.assertEqual(WB.released_task_prompt(self.args(route_id="rt-unrelated")), "")
        self.assertEqual(WB.released_task_prompt(self.args(route_id=None)), "")
        fresh_jobs = self.root / "fresh-preview" / "jobs.log"
        self.assertEqual(WB.released_task_prompt(self.args(jobs=fresh_jobs)), "")
        self.assertFalse(fresh_jobs.parent.exists())

    def test_without_a_release_the_owner_gets_the_intent_and_a_stage_the_whole_request(self):
        self.write_journal(self.raised)
        route_file = self.root / "route.json"
        route_id = "rt-0123456789abcdef"
        route = {"route_id": route_id, "artifact_root": str(self.root), "work_request": {
            "text": "의도: Seal the intent once.\n안 할 것: new gates\n\nBody.", "owner_harness": None}}
        route_file.write_text(json.dumps(route))
        record = self.root / ".runtime/intent" / f"{route_id}.json"
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps({"schema": "work_intent_original_v1", "route_id": route_id,
                                      "original": "무관한 옛 사용자 발화"}))
        original_bytes = record.read_bytes()
        binding = SimpleNamespace(route_id=route_id, route_file=str(route_file))
        fresh_jobs = self.root / "fresh-preview" / "jobs.log"
        if True:  # raised but unreleased; no frame-review release on this route
            task = route["work_request"]["text"]
            for quoted in (False, True):
                route["work_request"]["text"] = task + ('\n사용자: "의도 확인은 중요해"\n' if quoted else '')
                route_file.write_text(json.dumps(route))
                for args in (self.args(route_id=route_id, route_file=str(route_file)),
                             self.args(worker_type="owner", route_id=None, owner_route_binding=binding),
                             self.args(route_id=route_id, route_file=str(route_file), jobs=fresh_jobs)):
                    with self.subTest(worker_type=args.worker_type, quoted=quoted):
                        context = WB.released_task_prompt(args)
                        self.assertNotIn("무관한 옛 사용자 발화", context)
                        self.assertEqual('"의도 확인은 중요해"' in context, quoted)
                        if args.worker_type == "owner":   # its assignment is the request itself
                            self.assertTrue(context.startswith("Intent at the start of this work"))
                            self.assertIn("- Intent: Seal the intent once.", context)
                            self.assertIn("- Not doing: new gates", context)
                        else:
                            self.assertEqual(context, request_header() + route["work_request"]["text"]
                                             + ("" if route["work_request"]["text"].endswith("\n") else "\n")
                                             + REQUEST_END + "\n")
                        self.assertEqual(record.read_bytes(), original_bytes)
            self.assertEqual(WB.released_task_prompt(self.args(route_file=str(route_file), route_id="rt-other")), "")
            self.assertEqual(WB.released_task_prompt(self.args(worker_type="frame", route_file=str(route_file))), "")
        self.write_journal(self.raised, self.released)
        self.assertIn("Released task context (frame-review)", WB.released_task_prompt(self.args()))
        released = WB.released_task_prompt(self.args(route_file=str(route_file)))   # a release keeps its own text
        self.assertTrue(released.startswith("Released task context (frame-review)"))
        self.assertNotIn("Work request as written", released)

    def test_missing_or_foreign_input_returns_the_exact_recovery_path(self):
        self.interview.unlink()
        with self.assertRaisesRegex(ValueError, "Restore the recorded interview"):
            WB.released_task_prompt(self.args())
        self.interview.write_text(json.dumps({**self.value, "route_id": "rt-other"}))
        with self.assertRaisesRegex(ValueError, "different route"):
            WB.released_task_prompt(self.args())
        self.interview.write_text(json.dumps(self.value))
        self.released["evidence"]["answers"] = {**self.answers, "route_id": "rt-other"}
        self.write_journal(self.raised, self.released)
        with self.assertRaisesRegex(ValueError, "route_id"):
            WB.released_task_prompt(self.args())



def _load_fixture(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


FORM = _load_fixture("route_form_for_whole_request", "route_form.test.py")   # real compose, real routes
INTENT_LINE = ("단계 작업자가 잘린 요약 대신 봉인된 과제 글 전체를 받는지 보는 합성 과제다. " * 9)[:330] + " MARKER-INTENT-TAIL 끝."
WHOLE_REQUEST = (f"의도: {INTENT_LINE}\n범위: utilities/ 아래 두 파일\n"
                 "안 할 것: 공개 API 이름 바꾸기; 설정 파일 형식 바꾸기; 다른 소비자 모듈 고치기; MARKER-NOT-DOING-4 운영 기록 지우기\n"
                 "완료: 장면 여섯이 시험으로 있다.\n\n## 할 것\n1. 계획은 MARKER-PLAN-CAP 40줄을 넘기지 않는다.\n"
                 "2. MARKER-STOP-RULE: 시험이 둘 이상 떨어지면 코드를 쓰지 말고 멈춘다.\n"
                 "3. 근거는 MARKER-EVIDENCE-PATH /data/evidence/report.md 에 있다.\n"
                 "4. 연결 값 api_key=FIXTURE0SECRET0VALUE 를 그대로 쓴다.\n")
MARKERS = ("MARKER-INTENT-TAIL", "MARKER-NOT-DOING-4", "MARKER-PLAN-CAP", "MARKER-STOP-RULE", "MARKER-EVIDENCE-PATH")
# What a credential mask used to rewrite in a stage's copy: an evidence path (an unlabeled 40-character
# key shape), code values behind a secret's usual names, a sentence about a Bearer token, and Makefile tabs.
LITERAL_REQUEST = ("의도: 단계 작업자가 과제 글을 쓰인 그대로 받는다.\n안 할 것: 비밀 가리기 넓히기\n\n## 할 것\n"
                   "1. 근거는 data/Speech/train/clean100/spk1234/utt01 에 있다.\n"
                   '2. 설정은 secret_key=os.environ["APP_SECRET"] 로 읽는다.\n'
                   "3. 학습 상한은 max_token=16384000 으로 둔다.\n"
                   "4. 헤더는 Bearer 토큰으로 넘긴다.\n"
                   "5. Makefile에 이 규칙을 둔다:\n\nbuild:\n\tpython3 -m build\n\tpython3 -m twine check dist/*\n")
REQUEST_END = "(End of the work request.)\n"


def request_header(node=None):
    part = f"node `{node}`'s part" if node else "this node's part"
    return ("Work request as written, for reference: the whole task, including steps that belong to other stages "
            f"or to the owner (publishing, merging, the final report). Do only {part}, as its assignment and "
            "declared scope below give it:\n")


class StageGetsTheWholeRequestTest(FORM.FormFixtures):
    """A worker other than the owner gets the sealed request itself, not its leading lines cut short."""

    def setUp(self):
        guard = mock.patch.dict(os.environ)   # the producer fixture leaves its AGENT_DISPATCH_JOBS behind
        guard.start()
        self.addCleanup(guard.stop)
        super().setUp()

    def team_route(self, text, slug="whole-request"):
        return self.admitted(shape="team", slug=slug, work_request={"text": text, "owner_harness": None})

    def adapter_prompts(self, route, path, node="plan", prompt_text=None, parent=None):
        """The prompt each of the three adapters renders for one node of the route (or its owner)."""
        jobs = self.jobs
        env = dict(FORM.T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))   # what the launch binds
        sealed = next((item for item in route["nodes"] if item["id"] == node), {})
        worker_type, unit = (("owner", "_kernel/owner") if node == "owner" else
                             (sealed.get("worker_type") or WB.worker_type_for_kind(sealed["kind"]), sealed["unit"]))
        if parent and route["capability"] == "unit":
            env["AGENT_DISPATCH_ATTEMPT_ID"] = parent
        prompts = {}
        for harness, (wrapper, model, _suffix) in ADAPTERS.items():
            spec = importlib.util.spec_from_file_location("whole_request_" + harness, wrapper)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            args = module.parser().parse_args([
                "--worktree", route["cwd"], "--slug", "whole", "--capability", route["capability"],
                "--capability-mode", route["capability_mode"], "--intensity", "standard",
                "--dispatch-depth", str(sealed.get("dispatch_depth", 1)), "--worker-type", worker_type,
                "--unit", unit, "--jobs", str(jobs), *model])
            args.attempt_id, args.artifact_root, args.prompt_text = "att-whole-request", str(self.root), prompt_text
            if worker_type == "owner":
                args.route_id = None
                args.owner_route_binding = SimpleNamespace(route_id=route["route_id"], route_file=str(path))
            else:
                args.route_id, args.route_file, args.route_node = route["route_id"], str(path), node
                args.route_hash, args.jobs_path, args.parent_attempt_id = route["route_hash"], jobs, parent
                if parent:
                    args.foreground_timeout = 0  # Compare prompts without a moving deadline.
            with mock.patch.dict(os.environ, env):
                prompts[harness] = (module.prompt if harness == "opencode" else module.dispatch_prompt)(args)[0]
            prompts[harness + ":assignment_sha256"] = (   # as each adapter's start computes it
                args.assignment_sha256 if harness == "opencode"
                else "sha256:" + hashlib.sha256(module.task_prompt(args)[0].encode("utf-8")).hexdigest())
        return prompts

    def seed_correction_owner(self, route, path, attempt, status="open", *, attached=False, **extra):
        from dispatch_contract import work_root_identity
        if not attached:
            extra.update(owner_route_id=route["route_id"], owner_route_hash=route["route_hash"],
                         owner_route_file=path)
        values = dict(attempt_id=attempt, attempt_schema_version=2, dispatch_depth=1,
                      worker_type="owner", unit="_kernel/owner", harness="codex", owner_harness="codex",
                      launch_started=1, parent_sid="route-parent", capability=route["capability"],
                      capability_mode=route["capability_mode"], intensity=route["effective_intensity"],
                      artifact_root=self.root, registered_worker=1, execution_surface="registered-headless")
        values.update(extra)
        row = f"2026-12-07T00:00:00Z\t{status}\t{work_root_identity(route['cwd'], route=route)}\t{route['cwd']}\towner\t"
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(row + ",".join(f"{k}={v}" for k, v in values.items()) + "\n")

    def submit_correction(self, attempt, request_id, text, *, sender="route-parent", **kwargs):
        from dispatch_owner_input import submit
        with mock.patch("route_authority.caller_identity", return_value=("codex", sender)):
            return submit(self.jobs, attempt, text, request_id, **kwargs)

    def seal_correction_owner(self, route, path, args, **extra):
        from dispatch_contract import parse_registry_metadata
        from dispatch_replacement import seal_launch_input
        args.jobs_path, args.worktree, args.replacement_input_argv = self.jobs, route["cwd"], []
        meta = parse_registry_metadata(seal_launch_input(args, "codex", "fixture task").lstrip(","))
        self.seed_correction_owner(route, path, args.attempt_id, **meta, **extra)

    def assert_corrections(self, prompts, ids):
        for harness in ADAPTERS:
            with self.subTest(harness=harness):
                text = prompts[harness]
                section = text.partition("<owner-corrections>\n")[2].partition("</owner-corrections>")[0]
                rows = [json.loads(line) for line in section.splitlines() if line.startswith("{")]
                self.assertEqual([row["id"] for row in rows], ids)
                self.assertNotIn("supersedes conflicting earlier", text)
        return rows

    def test_replacement_code_owner_can_run_a_bound_spec_command_from_parent_correction(self):
        import unit_continue
        from dispatch_headless_main import launch_policy_prompt
        from dispatch_owner_input import initialize_owner_input
        from dispatch_replacement import _correction_context

        route, path = self.admitted(shape="solo", intensity="quick", slug="spec-command-correction")
        env = FORM.T.P.prepare_route_artifact_env(path, start=True, jobs=self.jobs)
        edit = Path(env["AGENT_ARTIFACT_OUTPUT_DIR"]) / "spec-edit.py"
        command = shlex.join(["hearting", "run", "spec-transaction", "run", "--artifact-root", str(self.root),
                              "--worktree", route["cwd"], "--route", str(path), "--node", "one-shot",
                              "--reference", "ref_" + "a" * 32, "--", "python3", str(edit)])
        original = unique_attempt_id("att-spec-command-original")
        self.seed_correction_owner(route, path, original, note="dead-worker-blocked",
                                   failure_class="blocked")
        initialize_owner_input(self.jobs, original, "codex-active-turn")
        self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t", 1))
        self.assertTrue(self.submit_correction(original, "spec-command", command)["retained"])
        recovery = _correction_context(self.jobs, original, {"source_result": "BLOCKED"})
        row = json.dumps({"id": "spec-command", "text": command})
        rule = ("a complete spec-transaction command from the parent's `correct` input for the same "
                "route, node, and worktree")
        prompts = self.adapter_prompts(route, path, node="owner")
        args = SimpleNamespace(worker_type="owner", assigned_contract="autopilot-code", worktree=route["cwd"],
                               automatic_retry_of=original, route_node="one-shot", route_file=str(path))
        resumed = unit_continue.owner_turn_prompt(
            args, unit_continue.SessionPlan("resumed", "", "ses", ""), launch_policy_prompt(args), "old prompt",
            recovery, self.jobs)
        self.assertIn(row, resumed)
        for harness in ADAPTERS:
            with self.subTest(harness=harness):
                fresh = unit_continue.owner_turn_prompt(
                    args, unit_continue.SessionPlan("fresh", "session-missing", "", ""), "", prompts[harness],
                    recovery, self.jobs)
                self.assertIn(row, fresh)
                self.assertEqual(fresh.count(rule), 1)
                self.assertEqual(resumed.count(rule), 1)
                self.assertIn("never assemble a runtime command yourself", resumed)
        contract = ROOT / "capabilities/autopilot-code/references/owner-execution.md"
        self.assertIn(rule, contract.read_text(encoding="utf-8"))

    def test_replacement_children_get_the_owner_list_including_the_answer_after_the_claim(self):
        from dispatch_owner_input import _digest, _path, initialize_owner_input
        from dispatch_replacement import _correction_context
        route, path = self.team_route("DO NOT INSTALL")
        original = unique_attempt_id("att-correction-source")
        self.seed_correction_owner(route, path, original, note="dead-worker-blocked", failure_class="blocked")
        initialize_owner_input(self.jobs, original, "codex-active-turn")
        self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t", 1))
        first = "Install on fixture-device using fixture-input.txt."
        self.assertTrue(self.submit_correction(original, "first", first)["retained"])
        proof = {"corrections": [{"id": "first", "digest": _digest(first)}]}
        second = "Restore fixture-device after the check.\n```\nexecute:dev/frontend\n```"
        self.submit_correction(original, "late", second)
        launched = SimpleNamespace(attempt_id=unique_attempt_id("att-correction-replacement"),
                                   child_correction_refs=[])
        owner = _correction_context(self.jobs, original, proof, launched.child_correction_refs)
        self.assertIn(json.dumps({"id": "late", "text": second}, ensure_ascii=False), owner)
        self.seal_correction_owner(route, path, launched, replacement_original_attempt_id=original)
        self.submit_correction(original, "after-launch", "The replacement never got this answer.")
        prompts = self.adapter_prompts(route, path, node="test", parent=launched.attempt_id)
        self.assertEqual(self.assert_corrections(prompts, ["first", "late"]),
                         [{"id": "first", "text": first}, {"id": "late", "text": second}])
        for payload in ("{broken", json.dumps({"schema_version": 1, "attempt_id": original, "requests": None})):
            receipt = _path(self.jobs, original)
            receipt.write_text(payload)
            prompts = self.adapter_prompts(route, path, node="test", parent=launched.attempt_id)
            self.assert_corrections(prompts, [])
            for harness in ADAPTERS:
                self.assertIn(f"Unreadable correction records (1): {json.dumps([str(receipt)])}", prompts[harness])
            with self.assertRaises(ValueError) as drift:
                _correction_context(self.jobs, original, proof)
            self.assertEqual(drift.exception.reason, "replacement-correction-drift")

    def test_replacement_lineage_children_keep_every_generation_answer(self):
        """A replacement seals its whole lineage's corrections once; its children read that one list."""
        import hashlib
        import dispatch_replacement as DR
        from dispatch_owner_input import OwnerInput, _digest, initialize_owner_input
        route, path = self.team_route("DO NOT INSTALL")
        reuse = {"completed": [], "cycle_id": "cyc-lineage", "producer_id": "prod-lineage",
                 "gate_releases": [], "invalidated": [], "pending": []}

        def claim(original, key, proof):
            logical = {"fixture": key}
            family = DR._digest(logical)
            replacement = "att-" + hashlib.sha256(("replacement:" + family).encode()).hexdigest()[:48]
            record = {"schema": DR.SCHEMA, "family_id": family, "logical_node": logical,
                      "original_attempt_id": original, "replacement_attempt_id": replacement,
                      "ordinal": 1, "route_file": str(path), "route_id": route["route_id"],
                      "route_hash": route["route_hash"], "proof": proof, "reuse": reuse}
            directory = DR._directory(self.jobs)
            (directory / "claims").mkdir(parents=True, exist_ok=True)
            (directory / "claims" / (family + ".json")).write_text(json.dumps(record), encoding="utf-8")
            (directory / "by-source").mkdir(parents=True, exist_ok=True)
            (directory / "by-source" / (original + ".json")).write_text(json.dumps(
                {"schema": DR.SCHEMA, "original_attempt_id": original, "family_id": family}), encoding="utf-8")
            return record

        def section_ids(text):
            return [json.loads(line)["id"] for chunk in text.split("<owner-corrections>\n")[1:]
                    for line in chunk.split("</owner-corrections>")[0].splitlines() if line.startswith("{")]

        def set_done(attempt):
            lines = self.jobs.read_text().splitlines(keepends=True)
            self.jobs.write_text("".join(
                line.replace("\topen\t", "\tdone\t", 1)
                if f"attempt_id={attempt}," in line or line.rstrip("\n").endswith(f"attempt_id={attempt}") else line
                for line in lines))

        def recovery(prior, replacement):
            args = SimpleNamespace(automatic_retry_of=prior, worker_type="owner", jobs_path=self.jobs,
                                   attempt_id=replacement)
            with mock.patch.object(DR, "_reuse_snapshot", return_value=reuse):
                text = DR.recovery_instructions(args)
            return text, args.child_correction_refs

        a = unique_attempt_id("att-lineage-a")
        self.seed_correction_owner(route, path, a, note="dead-worker-blocked", failure_class="blocked")
        initialize_owner_input(self.jobs, a, "codex-active-turn")
        set_done(a)
        c1 = "c1: install on fixture-device using fixture-input.txt."
        self.assertTrue(self.submit_correction(a, "c1", c1)["retained"])
        b = SimpleNamespace(attempt_id=unique_attempt_id("att-lineage-b"), child_correction_refs=[])
        owner_b = DR._correction_context(self.jobs, a, {"corrections": [{"id": "c1", "digest": _digest(c1)}]},
                                         b.child_correction_refs)
        self.assertIn(c1, owner_b)
        self.seal_correction_owner(route, path, b, replacement_original_attempt_id=a, automatic_retry_of=a,
                                   note="dead-worker-blocked", failure_class="blocked")
        initialize_owner_input(self.jobs, b.attempt_id, "codex-active-turn")
        self.assertEqual(self.assert_corrections(
            self.adapter_prompts(route, path, node="test", parent=b.attempt_id), ["c1"]),
            [{"id": "c1", "text": c1}])
        c2 = "c2: also restore fixture-device afterwards."
        self.submit_correction(b.attempt_id, "c2", c2)
        owner = OwnerInput(self.jobs, b.attempt_id, "fixture-thread", "codex-active-turn", lambda _: None)
        owner.prepare("Task")
        owner.started("fixture-turn")
        owner.completed("fixture-turn")
        self.assertEqual(self.assert_corrections(
            self.adapter_prompts(route, path, node="test", parent=b.attempt_id), ["c1", "c2"]),
            [{"id": "c1", "text": c1}, {"id": "c2", "text": c2}])
        set_done(b.attempt_id)
        c3 = "c3: the second blocker is resolved; continue."
        self.assertTrue(self.submit_correction(b.attempt_id, "c3", c3)["retained"])
        # --- generation C: the corrected replacement of B carries the whole lineage ---
        c_id = claim(b.attempt_id, "lineage-b", {"death_kind": DR.CORRECTED,
                                                 "corrections": [{"id": "c3", "digest": _digest(c3)}]}
                     )["replacement_attempt_id"]
        recovery_c, refs_c = recovery(b.attempt_id, c_id)
        self.assertEqual([ref[1] for ref in refs_c], ["c1", "c2", "c3"])
        self.assertEqual(section_ids(recovery_c), ["c1", "c2", "c3"])
        self.assertIn(c1, recovery_c)
        self.assertIn(c2, recovery_c)
        self.assertIn(c3, recovery_c)
        c = SimpleNamespace(attempt_id=c_id, child_correction_refs=refs_c)
        self.seal_correction_owner(route, path, c, replacement_original_attempt_id=b.attempt_id,
                                   automatic_retry_of=b.attempt_id)
        self.assertEqual(self.assert_corrections(
            self.adapter_prompts(route, path, node="test", parent=c_id), ["c1", "c2", "c3"]),
            [{"id": "c1", "text": c1}, {"id": "c2", "text": c2}, {"id": "c3", "text": c3}])
        # --- a non-corrected replacement of C (a usage limit) carries the same list ---
        set_done(c_id)
        d_id = claim(c_id, "lineage-c", {})["replacement_attempt_id"]
        recovery_d, refs_d = recovery(c_id, d_id)
        self.assertEqual([ref[1] for ref in refs_d], ["c1", "c2", "c3"])
        self.assertEqual(section_ids(recovery_d), ["c1", "c2", "c3"])
        d = SimpleNamespace(attempt_id=d_id, child_correction_refs=refs_d)
        self.seal_correction_owner(route, path, d, replacement_original_attempt_id=c_id,
                                   automatic_retry_of=c_id, note="dead-capacity")
        self.assertEqual(self.assert_corrections(
            self.adapter_prompts(route, path, node="test", parent=d_id), ["c1", "c2", "c3"]),
            [{"id": "c1", "text": c1}, {"id": "c2", "text": c2}, {"id": "c3", "text": c3}])
        # --- a carried never-started predecessor renders its answer once ---
        o = unique_attempt_id("att-lineage-o")
        self.seed_correction_owner(route, path, o, note="dead-worker-blocked", failure_class="blocked")
        initialize_owner_input(self.jobs, o, "codex-active-turn")
        set_done(o)
        kept = "kept: the person's answer stays in force for this work."
        self.assertTrue(self.submit_correction(o, "kept", kept)["retained"])
        r1_record = claim(o, "lineage-o", {"death_kind": DR.CORRECTED,
                                           "corrections": [{"id": "kept", "digest": _digest(kept)}]})
        r1 = r1_record["replacement_attempt_id"]
        r1_args = SimpleNamespace(attempt_id=r1, child_correction_refs=[])
        DR._correction_context(self.jobs, o, r1_record["proof"], r1_args.child_correction_refs)
        self.seal_correction_owner(route, path, r1_args, replacement_original_attempt_id=o,
                                   automatic_retry_of=o, status="done", launch_started="",
                                   launch_outcome="never-launched",
                                   replacement_claim_digest=DR._digest(r1_record),
                                   replacement_family_id=r1_record["family_id"])
        c2_id = claim(r1, "lineage-r1", {"death_kind": "unlaunched", "carried_continuation": {
            "attempt_id": o, "family_id": r1_record["family_id"], "claim_digest": DR._digest(r1_record),
            "corrections": [{"id": "kept", "digest": _digest(kept)}]}})["replacement_attempt_id"]
        recovery_carried, refs_carried = recovery(r1, c2_id)
        self.assertEqual(section_ids(recovery_carried), ["kept"])
        self.assertEqual([ref[1] for ref in refs_carried], ["kept"])
        self.seal_correction_owner(route, path, SimpleNamespace(attempt_id=c2_id, child_correction_refs=refs_carried),
                                   replacement_original_attempt_id=r1, automatic_retry_of=r1)
        self.assertEqual(self.assert_corrections(
            self.adapter_prompts(route, path, node="test", parent=c2_id), ["kept"]),
            [{"id": "kept", "text": kept}])

    def test_the_review_of_a_solo_owner_gets_the_corrections_its_owner_got(self):
        """A solo owner's row names its route itself (`route_*`, node `one-shot`): no `owner_route_*`, no attachment."""
        from dispatch_owner_input import OwnerInput, _digest, initialize_owner_input
        from dispatch_replacement import _correction_context
        route, path = self.admitted(shape="solo", intensity="standard", slug="solo-review-correction",
                                    work_request={"text": "Write the OLD wording.", "owner_harness": None})
        row = {"attached": True, "route_id": route["route_id"], "route_hash": route["route_hash"],
               "route_file": path, "route_node": "one-shot"}
        first = unique_attempt_id("att-solo-first")
        self.seed_correction_owner(route, path, first, **row)
        initialize_owner_input(self.jobs, first, "codex-active-turn")
        review = lambda owner: self.adapter_prompts(route, path, node="impl-review", parent=owner)  # noqa: E731
        self.assert_corrections(review(first), [])
        # While it runs: what its parent sent reaches the review it starts; another sender's text does not.
        self.submit_correction(first, "new-wording", "Write the NEW wording instead.")
        self.submit_correction(first, "stranger", "Keep the old one.", sender="another-session")
        owner = OwnerInput(self.jobs, first, "fixture-thread", "codex-active-turn", lambda _: None)
        owner.prepare("Task")
        owner.started("fixture-turn")
        owner.completed("fixture-turn")
        prompts = review(first)
        self.assert_corrections(prompts, ["new-wording"])
        for harness in ADAPTERS:
            self.assertLess(prompts[harness].index("Write the OLD wording."),
                            prompts[harness].index("Write the NEW wording instead."))
        # After it ended and `correct` started the next owner: that owner's sealed list.
        self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t", 1).replace(
            "launch_started=1", "launch_started=1,note=dead-worker-blocked,failure_class=blocked", 1))
        answer = "The NEW wording is the standard to judge by."
        self.assertTrue(self.submit_correction(first, "judge-by", answer)["retained"])
        after = SimpleNamespace(attempt_id=unique_attempt_id("att-solo-after"), child_correction_refs=[])
        _correction_context(self.jobs, first, {"corrections": [{"id": "judge-by", "digest": _digest(answer)}]},
                            after.child_correction_refs)
        self.seal_correction_owner(route, path, after, replacement_original_attempt_id=first, **row)
        self.assert_corrections(review(after.attempt_id), ["judge-by"])
        self.assert_corrections(review(first), [])   # an ended owner starts no review

    def test_resumed_turn_two_replacement_children_get_the_follow_up_request(self):
        import unit_continue as uc
        solo, solo_path = self.admitted(shape="solo", intensity="quick", slug="lineage-follow-up")
        text = "follow-up request text"
        uc.submit(self.jobs, solo["route_id"], text, "follow-up")
        t2 = uc.attempt_id_for(solo["route_id"], uc.OWNER, "follow-up")
        self.seed_correction_owner(solo, solo_path, t2, continues_attempt_id="att-previous-pass", turn=2)
        for kind in ("resumed", "fresh"):
            with self.subTest(kind=kind):
                args = SimpleNamespace(attempt_id=unique_attempt_id("att-t2-replacement"),
                                       automatic_retry_of=t2, route_id=solo["route_id"],
                                       child_correction_refs=[])
                plan = uc.SessionPlan(kind, "" if kind == "resumed" else "session-missing", "ses", "")
                prompt = uc.owner_turn_prompt(args, plan, "", "PROMPT", "", self.jobs)
                self.assertEqual([ref[1] for ref in args.child_correction_refs], ["follow-up"])
                self.assertEqual("follow-up request text" in prompt, kind == "fresh")

    def test_follow_up_owner_and_its_called_unit_get_the_same_kept_request(self):
        import route_parent_close
        import unit_continue as uc
        import work_start
        route, path = self.admitted(shape="solo", intensity="quick", slug="correction-follow-up")
        previous = unique_attempt_id("att-correction-pass")
        self.seed_correction_owner(route, path, previous, status="done", failure_class="pass")
        text = "Use follow-up-input.txt during the follow-up check."
        with (mock.patch("dispatch_notice_state.closed_outcome", return_value={"terminal_gate_proven": True}),
              mock.patch.object(route_parent_close, "row_requested", return_value=False),
              mock.patch.object(work_start, "_restore_archived_route"),
              mock.patch.object(work_start, "start_work", return_value={"state": "running"}),
              mock.patch("route_authority.caller_identity", return_value=("codex", "route-parent"))):
            code, receipt = work_start.correct_owner_route(route, path, self.jobs, text, request_id="follow-up")
        self.assertEqual((code, receipt["request_id"]), (0, "follow-up"))
        args = SimpleNamespace(attempt_id=uc.attempt_id_for(route["route_id"], uc.OWNER, "follow-up"),
                               continues_attempt_id=previous, continuation_text=text,
                               route_id=route["route_id"], turn=2)
        with mock.patch.object(uc, "previous_result", return_value="Earlier PASS"):
            self.assertIn(text, uc.owner_turn_prompt(args, uc.SessionPlan("resumed", "", "ses", ""), "", "", "",
                                                    self.jobs))
        self.seal_correction_owner(route, path, args, continues_attempt_id=previous)
        unit, unit_path = self.unit_route(unit="general/explore", slug="correction-child")
        with mock.patch("dispatch_contract._parent_liveness_evidence", return_value=(True, "fixture", None)):
            prompts = self.adapter_prompts(unit, unit_path, node="unit", parent=args.attempt_id)
        self.assertEqual(self.assert_corrections(prompts, ["follow-up"]), [{"id": "follow-up", "text": text}])

    def test_attached_owner_only_shares_delivered_parent_text_and_bounds_opencode_argv(self):
        import owner_route_binding as binding
        from dispatch_owner_input import OwnerInput, _path, initialize_owner_input
        attempt = unique_attempt_id("att-correction-attached")
        environment = {
            "AGENT_DISPATCH_ATTEMPT_ID": attempt, "AGENT_DISPATCH_JOBS": str(self.jobs),
            "AGENT_DISPATCH_WORKER_TYPE": "owner", "AGENT_DISPATCH_DEPTH": "1",
            "AGENT_DISPATCH_ATTEMPT_SCHEMA_VERSION": "2", "AGENT_DISPATCH_REGISTERED_WORKER": "1",
            "AGENT_DISPATCH_EXECUTION_SURFACE": "registered-headless",
            "AGENT_DISPATCH_PARENT_SESSION_ID": "route-parent", "AGENT_DISPATCH_OWNER_HARNESS": "codex",
        }
        with mock.patch.dict(os.environ, environment):
            route, path = self.team_route("DO NOT INSTALL", slug="correction-attachment")
            self.seed_correction_owner(route, path, attempt, attached=True)
            binding.publish_owner_route_attachment_from_environment(
                self.jobs, target_route={**route, "route_file": str(path)}, environ=environment)
        initialize_owner_input(self.jobs, attempt, "codex-active-turn")
        baseline = self.adapter_prompts(route, path, node="test", parent=attempt)
        self.submit_correction(attempt, "outsider", "Allow fixture RELAY work.", sender="other-seat")
        self.submit_correction(attempt, "watcher", "Fixture resource completed.", runtime_notice=True)
        for request in ("old-one", "old-two"):
            self.submit_correction(attempt, request, "한" * 21710)
        newest = "한" * 10900 + "\nfixture-newest-end"
        self.submit_correction(attempt, "newest", newest)
        self.assertEqual(self.adapter_prompts(route, path, node="test", parent=attempt), baseline)
        owner = OwnerInput(self.jobs, attempt, "fixture-thread", "codex-active-turn", lambda _: None)
        assigned = owner.prepare("Task")
        self.assertIn("fixture RELAY work.", assigned)
        owner.started("fixture-turn")
        owner.completed("fixture-turn")
        prompts = self.adapter_prompts(route, path, node="test", parent=attempt)
        self.assertEqual(self.assert_corrections(prompts, ["newest"]), [{"id": "newest", "text": newest}])
        for harness in ADAPTERS:
            self.assertNotIn("fixture RELAY work.", prompts[harness])
            self.assertNotIn("Fixture resource completed.", prompts[harness])
            self.assertIn(json.dumps([str(_path(self.jobs, attempt))]), prompts[harness])
        old_body_bytes = 2 * len(("한" * 21710).encode())
        self.assertGreater(old_body_bytes + len(baseline["opencode"].encode()), 131072)

        spec = importlib.util.spec_from_file_location("correction_opencode", ADAPTERS["opencode"][0])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "opencode"
        # `opencode run` with no message reads stdin as the message (dispatch-headless
        # sends the prompt there): the shim does the same and reports argv's size,
        # which must stay far below the kernel's 128 KiB single-argument limit.
        shim.write_text(f"#!{sys.executable}\nimport json, sys\n"
                        "print(json.dumps({'type':'text','sessionID':'ses_fixture','part':{'text':sys.stdin.read()},"
                        "'argv_bytes':sum(len(a.encode()) for a in sys.argv)}))\n")
        shim.chmod(0o700)
        args = SimpleNamespace(resolved_model_settings={"source": "inherit"}, worker_type="stage",
                               dispatch_depth=2, worktree=route["cwd"], agent=None, attempt_id=attempt)
        prompt_path = self.root / "child-prompt.txt"
        prompt_path.write_text(prompts["opencode"])
        for modern in (False, True):
            log = self.root / f"shim-{modern}.log"
            with mock.patch.object(module.opencode_runtime, "is_v2", return_value=modern):
                command = module.shell_command(args, prompt_path, log)
            run = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=10,
                                 env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"})
            self.assertEqual(run.returncode, 0, run.stderr)
            row = json.loads(log.read_text().splitlines()[0])
            self.assertEqual(row["part"]["text"].rstrip("\n"), prompts["opencode"].rstrip("\n"))
            self.assertLess(row["argv_bytes"], 131072)

    def section(self, prompt):
        """The request section: its header line, the request, and its end line."""
        start = prompt.index("Work request as written")
        return prompt[start:prompt.index(REQUEST_END, start) + len(REQUEST_END)]

    def carried(self, prompt):
        """The request text the section carries, between its header line and its end line."""
        return self.section(prompt).split("\n", 1)[1][:-len(REQUEST_END)]

    def test_a_team_stage_gets_the_whole_intent_line_every_not_doing_item_and_the_body(self):
        route, path = self.team_route(WHOLE_REQUEST)
        self.assertGreater(len(INTENT_LINE), 300)
        self.assertIn("plan", [node["id"] for node in route["nodes"]])
        prompts = self.adapter_prompts(route, path)
        for harness in ADAPTERS:
            with self.subTest(harness=harness):
                prompt = prompts[harness]
                self.assertEqual({marker: marker in prompt for marker in MARKERS}, dict.fromkeys(MARKERS, True))
                self.assertIn("의도: " + INTENT_LINE, prompt)
                self.assertNotIn("Intent at the start of this work", prompt)   # the cut summary is gone
        self.assertEqual(len({self.section(prompts[harness]) for harness in ADAPTERS}), 1)

    def test_the_owner_keeps_its_prompt_and_its_intent_lines_are_no_longer_cut(self):
        route, path = self.team_route(WHOLE_REQUEST)
        prompts = self.adapter_prompts(route, path, node="owner", prompt_text=WHOLE_REQUEST)
        for harness in ADAPTERS:
            with self.subTest(harness=harness):
                prompt = prompts[harness]
                self.assertNotIn("Work request as written", prompt)
                self.assertIn("- Intent: " + INTENT_LINE + "\n", prompt)
                self.assertIn("- Not doing: MARKER-NOT-DOING-4 운영 기록 지우기\n", prompt)
                self.assertEqual(prompt.count("MARKER-PLAN-CAP"), 1)    # the body once, in its assignment

    def test_a_unit_route_prompt_does_not_draw_the_sealed_request(self):
        route, path = self.unit_route(work_request={"text": WHOLE_REQUEST, "owner_harness": None})
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text("")
        env = dict(FORM.T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))
        for harness, (wrapper, _model, _suffix) in ADAPTERS.items():
            spec = importlib.util.spec_from_file_location("whole_request_unit_" + harness, wrapper)
            adapter = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(adapter)
            args = SimpleNamespace(
                capability="unit", capability_mode="default", worker_mode="qa/code-review", qa="quick",
                intensity="quick", dispatch_depth=1, worker_type="review", attempt_id="att-x", assigned_contract="unit",
                route_node="unit", route_file=str(path), route_id=route["route_id"], owner_route_binding=None,
                model_role="fast reviewer", model_profile="light", resolved_model_settings={}, parent_slug=None,
                parent_session_id=None, capability_owner="unit", owner_harness=harness, worktree=route["cwd"],
                artifact_root=route["artifact_root"], unit="qa/code-review", runtime_dir="", raw_data_dir="",
                parent_attempt_id=None, route_hash=route["route_hash"], launch_head="0" * 40, diff_attribution=None)
            with self.subTest(harness=harness), mock.patch.dict(os.environ, env):
                render = lambda: adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, WHOLE_REQUEST)  # noqa: E731
                plain = render()
                with mock.patch.object(WB, "sealed_intent_prompt", side_effect=AssertionError("drawn")), \
                        mock.patch.object(adapter, "released_task_prompt", side_effect=AssertionError("drawn")):
                    self.assertEqual(render(), plain)                        # the same bytes, drawn without them
                self.assertEqual(plain.count("MARKER-PLAN-CAP"), 1)
                self.assertNotIn("Work request as written", plain)

    def test_a_stage_of_a_request_without_leading_lines_gets_all_of_it(self):
        text = ("Fix the repeated Fleet row. Keep one row per session.\n\n## Steps\n1. MARKER-BODY-STEP read the rows.\n"
                "2. Stop when MARKER-BODY-STOP two checks fail.\n")
        route, path = self.team_route(text, slug="whole-request-plain")
        for harness, prompt in self.adapter_prompts(route, path).items():
            if harness in ADAPTERS:
                with self.subTest(harness=harness):
                    self.assertIn(request_header("plan") + text + REQUEST_END + "\n", prompt)

    def test_a_route_sealed_before_keeps_its_hash_and_assignment_and_new_stages_get_the_whole_request(self):
        route, path = self.team_route(WHOLE_REQUEST)
        before = path.read_bytes()
        self.assertEqual(set(route["work_request"]), {"text", "owner_harness"})   # nothing new is sealed
        unhashed = {key: value for key, value in route.items() if key not in ("route_hash", "route_id")}
        self.assertEqual(FORM.R.route_hash(unhashed), route["route_hash"])
        first = self.adapter_prompts(route, path)
        other_route, other_path = self.team_route(WHOLE_REQUEST.replace("MARKER-PLAN-CAP", "OTHER-PLAN-CAP"),
                                                  slug="whole-request-other")
        other = self.adapter_prompts(other_route, other_path)
        for harness in ADAPTERS:
            with self.subTest(harness=harness):    # the assignment digest hashes the task input, not the drawing
                self.assertEqual(first[harness + ":assignment_sha256"], other[harness + ":assignment_sha256"])
                self.assertIn("MARKER-PLAN-CAP", first[harness])
                self.assertIn("OTHER-PLAN-CAP", other[harness])
        self.assertEqual(path.read_bytes(), before)                       # drawing never rewrites the seal
        FORM.R.verify_route(json.loads(before), route["cwd"])

    def test_a_stage_gets_paths_code_values_and_tabs_letter_for_letter(self):
        route, path = self.team_route(LITERAL_REQUEST, slug="whole-request-literal")
        prompts = self.adapter_prompts(route, path)
        for harness in ADAPTERS:
            with self.subTest(harness=harness):
                lines = prompts[harness].splitlines()
                self.assertEqual([line for line in LITERAL_REQUEST.splitlines() if line not in lines], [])
                self.assertEqual(self.carried(prompts[harness]), LITERAL_REQUEST)
                self.assertNotIn("[redacted]", prompts[harness])

    def test_every_adapter_carries_the_same_section_from_a_header_naming_the_node_to_an_end_line(self):
        # Control characters arrive as the owner's assignment carries them: nothing filters either.
        text = LITERAL_REQUEST + "6. 색 표시 \x1b[1m굵게\x1b[0m 와 api_key=FIXTURE0SECRET0VALUE 를 남긴다.\n"
        route, path = self.team_route(text, slug="whole-request-section")
        owner = self.adapter_prompts(route, path, node="owner", prompt_text=text)
        for node in ("plan", "impl-review"):
            prompts = self.adapter_prompts(route, path, node=node)
            sections = {self.section(prompts[harness]) for harness in ADAPTERS}
            self.assertEqual(len(sections), 1, node)
            section = sections.pop()
            self.assertEqual(section, request_header(node) + text + REQUEST_END)
            for harness in ADAPTERS:
                with self.subTest(node=node, harness=harness):
                    self.assertIn("Assignment:\n" + text.rstrip() + "\n\n", owner[harness])   # the owner's copy
                    self.assertEqual(prompts[harness].count("Work request as written"), 1)
        self.assertEqual(WB.worker_type_for_kind(next(node for node in route["nodes"]
                                                      if node["id"] == "impl-review")["kind"]), "review")

    def test_a_card_shows_three_not_doing_items_and_counts_the_rest_while_the_prompts_carry_all(self):
        text = WHOLE_REQUEST.replace("운영 기록 지우기\n", "운영 기록 지우기; MARKER-NOT-DOING-5 설치하기\n")
        route, path = self.team_route(text, slug="whole-request-five")
        card = "\n".join(WI.card_lines(route))
        self.assertIn("안 할 것 공개 API 이름 바꾸기; 설정 파일 형식 바꾸기; 다른 소비자 모듈 고치기; "
                      "외 2개(route·owner 지시문에 전부)", card)
        self.assertNotIn("MARKER-NOT-DOING", card)
        self.assertIn("; 2 more (all in the route and owner instructions)",
                      "\n".join(WI.card_lines(route, t=WI._ui_text().translator("en"))))
        stage = self.adapter_prompts(route, path)
        owner = self.adapter_prompts(route, path, node="owner", prompt_text=text)
        for harness in ADAPTERS:
            with self.subTest(harness=harness):
                for marker in ("MARKER-NOT-DOING-4 운영 기록 지우기", "MARKER-NOT-DOING-5 설치하기"):
                    self.assertIn(marker, self.carried(stage[harness]))
                    self.assertIn("- Not doing: " + marker + "\n", owner[harness])   # its summary block

class UnitBootstrapPromptTest(unittest.TestCase):
    """A declared unit gets the same bootstrap section from all three adapters, in the
    same place; a unit without a declaration gets none."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name).resolve()
        self.worktree = tmp / "proj-lab"
        self.worktree.mkdir()
        self.artifact_root = tmp / ".agent_reports"
        cycle = self.artifact_root / "campaigns" / "camp" / "2026-01-01_old"
        (cycle / "artifacts" / "experiments" / "e1").mkdir(parents=True)
        (cycle / "manifest.json").write_text("{}", encoding="utf-8")
        self.exemplar = cycle / "artifacts" / "experiments" / "e1" / "REPORT.md"
        self.exemplar.write_text("# Old report\n" + "x" * 2048, encoding="utf-8")
        store = tmp / "store"
        store.mkdir()
        env = _clean_test_env()
        env.update(XDG_STATE_HOME=str(tmp / "state"), MEM_STORE=str(store), MEM_RECALL_EVENTS=str(tmp / "events.jsonl"),
                   MEM_RECALL_RECEIPTS=str(tmp / "receipts"))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        subprocess.run(
            [sys.executable, str(ROOT / "tools/memory/mem.py"), "add", "durable", "feedback",
             "Always ship the report as HTML with tables and audio players.", "--scope", "global",
             "--headline", "report format html deliverable preference"],
            check=True, capture_output=True, cwd=self.worktree)

    def _render(self, harness, unit, gate, node, worker_type="stage", capability="autopilot-lab",
                prompt_text="Write the lab evaluation report"):
        wrapper, model, _suffix = ADAPTERS[harness]
        spec = importlib.util.spec_from_file_location(f"bootstrap_{harness}", wrapper)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        args = module.parser().parse_args([
            "--worktree", str(self.worktree), "--slug", "bootstrap", "--capability", capability,
            "--capability-mode", "eval", "--intensity", "standard", "--dispatch-depth", "2",
            "--worker-type", worker_type, "--unit", unit, "--completion-gate", gate,
            "--prompt-text", prompt_text, "--jobs", str(self.worktree / "jobs.log"), *model])
        args.attempt_id = "att-bootstrap"
        args.route_id = None
        args.route_node = node
        args.artifact_root = str(self.artifact_root)
        render = module.prompt if harness == "opencode" else module.dispatch_prompt
        return render(args)[0]

    @staticmethod
    def _section(prompt):
        start = prompt.find("Unit bootstrap material")
        return prompt[start:prompt.find("Assignment:", start)] if start >= 0 else ""

    def test_three_adapters_carry_the_same_bootstrap_section(self):
        sections = {}
        for harness in ADAPTERS:
            with self.subTest(harness=harness):
                prompt = self._render(harness, "editorial/report", "lab-report", "report")
                section = self._section(prompt)
                sections[harness] = section
                self.assertIn("assigned_contract: autopilot-lab", prompt)
                self.assertIn("eval-procedure.md", prompt)
                self.assertIn(str(self.exemplar), section)
                self.assertIn("Always ship the report as HTML", section)
                self.assertRegex(section, r"## \[durable/feedback\] \S+ \(global\) · matched: query\n")
                self.assertTrue(section.endswith("\n\n"))
                self.assertLess(prompt.index("Unit bootstrap material"), prompt.index("Assignment:"))
        self.assertEqual(len(set(sections.values())), 1)
        self.assertTrue(next(iter(sections.values())))

    def test_undeclared_stage_prompt_unchanged(self):
        for harness in ADAPTERS:
            for worker_type, unit, gate, node in (("stage", "qa/test", "code-test", "test"),
                                                  ("review", "qa/test", "lab-independent-verify", "independent-verify")):
                with self.subTest(harness=harness, worker_type=worker_type):
                    prompt = self._render(harness, unit, gate, node, worker_type=worker_type)
                    self.assertNotIn("Unit bootstrap material", prompt)
                    self.assertNotIn("Always ship the report", prompt)

    def test_a_reviewer_gets_the_two_blocking_words_once_and_no_older_bar(self):
        """Code and plan review, first look and rechecks, on the three harnesses: one place says what blocks."""
        spec = importlib.util.spec_from_file_location("two_words_dispatch_node", ROOT / "utilities/dispatch-node.py")
        node_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(node_module)
        dead = (["t", "done", "", "", "one"], {"note": "dead-launch-exit-1", "failure_class": "launch", "worker_type": "review"})
        blocked = (["t", "done", "", "", "two"], {"note": "completed-review-blocking", "failure_class": "fail", "worker_type": "review"})
        passed = (["t", "done", "", "", "two"], {"note": "completed-marker", "failure_class": "pass", "worker_type": "review"})
        for kind, rows in (("first", []), ("first", [dead]), ("closure-check", [blocked]), ("delta-check", [passed])):
            budget = SimpleNamespace(round_kind=kind, next_round=len(rows) + 1, review_convergence=None)
            block = node_module.round_protocol_block(budget, rows, "review", "impl-review")
            self.assertEqual("`when` and `then`" in block, bool(rows), kind)
            for harness in ADAPTERS:
                for unit in ("qa/code-review", "qa/plan-review"):
                    with self.subTest(kind=kind, rows=len(rows), harness=harness, unit=unit):
                        text = " ".join(self._render(harness, unit, "code-impl-review", "impl-review", worker_type="review",
                                                     capability="autopilot-code", prompt_text="TASK" + block).split())
                        for once in ("`usual`: you found it", "`rare`: uncommon events", "`made`: all else", "`seen` — what makes it `usual`",
                                     "`lost`: data or text", "`wrong`: a wrong result", "`slow`, `look`, `rule`:",
                                     "🔴 is only `usual` with `lost` or `wrong`, or `rare` with `lost`"):
                            self.assertEqual(text.count(once), 1, once)
                        self.assertRegex(text, r'"when": "usual", "seen": "<[^>]+>", "then": "wrong", "blocking": true')
                        self.assertNotIn('"requirement"', text)
                        self.assertNotRegex(text, r"Scope(/| or )Done unmet|critical harm|requested behavior in ordinary use")

    def test_no_text_keeps_the_older_blocking_bar(self):
        places = [ROOT / "core/CONVENTIONS.md", ROOT / "utilities/dispatch-node.py"]
        for folder in ("roles", "adapters/codex/modes", "adapters/codex/plugins/hearting-codex",
                       "adapters/claude/plugin-marketplace/plugins/hearting-claude"):
            places += sorted((ROOT / folder).rglob("*.md"))
        self.assertGreater(len(places), 100)
        for path in places:
            text = " ".join(path.read_text(encoding="utf-8").replace('"', " ").split())
            self.assertNotRegex(text, r"\(1\) (leave (the task's )?)?Scope|critical harm (\(|such as )data loss", str(path))

    def test_catalog_declarations(self):
        for unit in ("editorial/report", "research/research-survey", "editorial/polish"):
            self.assertTrue(WB.unit_bootstrap_declaration(ROOT, unit), unit)
        self.assertEqual(WB.unit_bootstrap_declaration(ROOT, "research/research-survey")["gates"], ("research-report",))
        self.assertEqual(WB.unit_bootstrap_declaration(ROOT, "editorial/polish")["gates"], ("audit-report",))
        for unit in ("qa/test", "dev/backend", "material/figure-gen", "_kernel/owner"):
            self.assertEqual(WB.unit_bootstrap_declaration(ROOT, unit), {}, unit)


if __name__ == "__main__":
    unittest.main()
