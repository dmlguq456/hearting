#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import json
import importlib.util
import os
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
                    blocks[harness] = prompt[prompt.index("Route steps (sealed route"):].split("\n\n")[0]
            self.assertEqual(len(set(blocks.values())), 1)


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

    def test_only_bound_delivered_corrections_reach_new_stage_and_unit_prompts(self):
        import dispatch_owner_input as owner_input
        import dispatch_contract

        parent = unique_attempt_id("att-scope-parent")
        other = unique_attempt_id("att-unrelated-owner")
        route_file = self.root / "route.json"
        route = {"route_id": self.route_id, "route_hash": "scope-hash", "cwd": str(self.root),
                 "work_request": {"text": "DO NOT INSTALL"}}
        route_file.write_text(json.dumps(route))
        self.write_journal()
        self.jobs.write_text(
            f"2026-12-07T00:00:00Z\topen\t{self.root}\t{self.root}\towner\t"
            f"attempt_id={parent},worker_type=owner,dispatch_depth=1,launch_started=1,"
            f"owner_route_id={self.route_id},owner_route_hash=scope-hash\n"
            f"2026-12-07T00:00:01Z\topen\t{self.root}\t{self.root}\tother\t"
            f"attempt_id={other},worker_type=owner,dispatch_depth=1,launch_started=1,"
            "owner_route_id=rt-unrelated,owner_route_hash=other-hash\n")
        args = self.args(route_file=route_file, route_node="test", parent_attempt_id=parent,
                         worktree=self.root)
        ordinary = WB.sealed_intent_prompt(args)
        self.assertEqual(WB.released_task_prompt(args).encode(), ordinary.encode())

        item = {"id": "fixture-approval", "text": "Install and restore only fixture-device using fixture-input.txt."}
        item["digest"] = owner_input._digest(item["text"])
        receipt = owner_input._path(self.jobs, parent)
        receipt.parent.mkdir(parents=True)

        def store(state):
            receipt.write_text(json.dumps({"schema_version": 1, "attempt_id": parent,
                                           "requests": [{**item, "state": state}]}))

        for state in ("queued", "sending", "delivery-unknown", "undelivered", "retained"):
            with self.subTest(state=state):
                store(state)
                self.assertEqual(WB.released_task_prompt(args).encode(), ordinary.encode())
        for state in ("accepted", "turn-completed"):
            with self.subTest(state=state):
                store(state)
                stage = WB.released_task_prompt(args)
                with mock.patch.object(dispatch_contract, "_parent_liveness_evidence",
                                       return_value=(True, "fixture-parent", None)):
                    called_unit = WB.owner_correction_prompt(args, caller=parent)
                self.assertEqual(stage, ordinary + called_unit)
                for token in (item["id"], "fixture-device", "fixture-input.txt",
                              "Only for the targets and actions explicitly approved",
                              "All other restrictions"):
                    self.assertIn(token, called_unit)
        self.assertEqual(WB.released_task_prompt(self.args(
            route_file=route_file, route_node="test", parent_attempt_id=other)).encode(), ordinary.encode())
        args.worktree = self.root / "different-worktree"
        self.assertEqual(WB.owner_correction_prompt(args, caller=parent), "")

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

    def adapter_prompts(self, route, path, node="plan", prompt_text=None):
        """The prompt each of the three adapters renders for one node of the route (or its owner)."""
        jobs = self.jobs
        env = dict(FORM.T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))   # what the launch binds
        sealed = next((item for item in route["nodes"] if item["id"] == node), {})
        worker_type, unit = (("owner", "_kernel/owner") if node == "owner"
                             else (WB.worker_type_for_kind(sealed["kind"]), sealed["unit"]))
        prompts = {}
        for harness, (wrapper, model, _suffix) in ADAPTERS.items():
            spec = importlib.util.spec_from_file_location("whole_request_" + harness, wrapper)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            args = module.parser().parse_args([
                "--worktree", route["cwd"], "--slug", "whole", "--capability", "autopilot-code",
                "--capability-mode", "dev", "--intensity", "standard",
                "--dispatch-depth", "1" if worker_type == "owner" else "2", "--worker-type", worker_type,
                "--unit", unit, "--jobs", str(jobs), *model])
            args.attempt_id, args.artifact_root, args.prompt_text = "att-whole-request", str(self.root), prompt_text
            if worker_type == "owner":
                args.route_id = None
                args.owner_route_binding = SimpleNamespace(route_id=route["route_id"], route_file=str(path))
            else:
                args.route_id, args.route_file, args.route_node = route["route_id"], str(path), node
            with mock.patch.dict(os.environ, env):
                prompts[harness] = (module.prompt if harness == "opencode" else module.dispatch_prompt)(args)[0]
            prompts[harness + ":assignment_sha256"] = (   # as each adapter's start computes it
                args.assignment_sha256 if harness == "opencode"
                else "sha256:" + hashlib.sha256(module.task_prompt(args)[0].encode("utf-8")).hexdigest())
        return prompts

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

    def _render(self, harness, unit, gate, node, worker_type="stage", capability="autopilot-lab"):
        wrapper, model, _suffix = ADAPTERS[harness]
        spec = importlib.util.spec_from_file_location(f"bootstrap_{harness}", wrapper)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        args = module.parser().parse_args([
            "--worktree", str(self.worktree), "--slug", "bootstrap", "--capability", capability,
            "--capability-mode", "eval", "--intensity", "standard", "--dispatch-depth", "2",
            "--worker-type", worker_type, "--unit", unit, "--completion-gate", gate,
            "--prompt-text", "Write the lab evaluation report", "--jobs", str(self.worktree / "jobs.log"), *model])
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

    def test_catalog_declarations(self):
        for unit in ("editorial/report", "research/research-survey", "editorial/polish"):
            self.assertTrue(WB.unit_bootstrap_declaration(ROOT, unit), unit)
        self.assertEqual(WB.unit_bootstrap_declaration(ROOT, "research/research-survey")["gates"], ("research-report",))
        self.assertEqual(WB.unit_bootstrap_declaration(ROOT, "editorial/polish")["gates"], ("audit-report",))
        for unit in ("qa/test", "dev/backend", "material/figure-gen", "_kernel/owner"):
            self.assertEqual(WB.unit_bootstrap_declaration(ROOT, unit), {}, unit)


if __name__ == "__main__":
    unittest.main()
