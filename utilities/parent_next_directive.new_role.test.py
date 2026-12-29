#!/usr/bin/env python3
"""A sealed team route says how another approved role continues it: one filled compose line, shown and
never run (`parent_next_directive.new_role_route`, OPERATIONS §5.10a, WORKFLOW §0.2.1)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S = _load("compose_input_sources_for_new_role", "compose_input_sources.test.py")
T, R, P = S.T, S.R, S.P
import dispatch_mode_contract as DMC  # noqa: E402
import parent_next_directive as PND  # noqa: E402

CHOICES = "<dev/frontend|dev/new-lib|dev/refactor>"
LEAD = ("execute=dev/backend is sealed and this route has no slot for another role; after this route ends, "
        "the parent session runs this once it has confirmed the user's approval "
        "(an owner hands it up as BLOCKED; the brief quotes the approval): ")


def refusal(route, node_id, unit):
    args = SimpleNamespace(capability_mode=route["capability_mode"], route_node=node_id, unit=unit)
    with unittest.TestCase().assertRaises(DMC.DispatchModeContractError) as caught:
        DMC.validate_route_mode_axes(args, route)
    return caught.exception


class NewRoleRouteTest(S.SourceBase):
    def setUp(self):
        super().setUp()
        self.jobs = self.root / "jobs.log"
        self.jobs.touch()
        self.message = self.root / "correction.md"
        self.message.write_text("approved: also build the frontend\n", encoding="utf-8")

    def team(self):
        """The design's scene: team plan -> execute(dev/backend) -> impl-review -> test, plan and execute done,
        its cycle holding plan.md and checklist.md."""
        route = self.compose(graph="plan,execute,impl-review,test", campaign_key="k-new-role")
        route_file = Path(T.L.admit_runtime_route(self.root, route).route_file)
        cycle = P.begin(self.root, route_file=route_file, capability="autopilot-code",
                        intensity=route["effective_intensity"])
        for rel in ("plan.md", "checklist.md"):
            self.write_output(cycle, rel=rel, data=b"x\n")
        evidence = self.root / "done.md"
        evidence.write_text("PASS\n", encoding="utf-8")
        for node in route["nodes"][:2]:
            R.write_completion_marker(route, node, node["id"], evidence, attempt_id=f"att-fixture-{node['id']}",
                                      attempt_metadata={"attempt_schema_version": 2, "dispatch_depth": 2,
                                                        "transport": "headless", "registered_worker": "1",
                                                        "execution_surface": "registered-headless",
                                                        "fallback_hop": "same-harness-headless"})
        return route, route_file, cycle

    def correct(self, route_file):
        """`capability-route.py correct --route <file> --message-file <file>` to the route's live owner."""
        argv = ["capability-route.py", "correct", "--jobs", str(self.jobs), "--route", str(route_file),
                "--message-file", str(self.message)]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(R, "_correct_attempt_argument", return_value="att-owner"), \
                mock.patch.object(R, "_current_owner_attempt", return_value="att-owner"), \
                mock.patch("dispatch_owner_input.submit", return_value={"retained": False, "request_id": "input-1"}), \
                mock.patch("dispatch_owner_input.blocked_owner_answers", return_value=[]):
            self.assertEqual(R.main(), 0)
        return json.loads(out.getvalue())

    def test_the_correct_receipt_names_the_new_route_and_that_command_composes_the_chosen_role(self):
        route, route_file, cycle = self.team()
        receipt = self.correct(route_file)
        line = receipt["new_role_route"]
        self.assertTrue(line.startswith(LEAD), line)
        command = shlex.split(line[len(LEAD):])
        self.assertEqual(command[:2], [sys.executable, str(ROOT / "utilities/capability-route.py")])
        self.assertEqual(command[2:], ["compose", "--start", "--shape", "team", "--capability", "autopilot-code",
                                       "--capability-mode", "dev", "--graph", f"execute:{CHOICES},impl-review,test",
                                       "--parent-cycle", cycle["cycle_id"], "--cwd", str(route["cwd"]),
                                       "--prompt-file", "<brief>"])
        # The refusal of `--unit dev/frontend` on the sealed execute fills the same line from that argument.
        filled = refusal(route, "execute", "dev/frontend").fields["new_role_route"]
        self.assertTrue(filled.startswith(LEAD), filled)
        filled_command = shlex.split(filled[len(LEAD):])
        self.assertEqual(filled_command, [token.replace(CHOICES, "dev/frontend") for token in command])
        options = dict(zip(*[iter(filled_command[4:])] * 2))
        new = R.compose_route(capability=options["--capability"], capability_mode=options["--capability-mode"],
                              shape=options["--shape"], graph=options["--graph"], cwd=Path(options["--cwd"]),
                              parent_cycle_id=options["--parent-cycle"], slug="new-role",
                              artifact_root=self.root, spec_read="fixture",
                              dispatch_evidence={"tuples": [T.nested("claude", "codex")]})
        self.assertEqual([node["id"] for node in new["nodes"]], ["execute", "impl-review", "test"])
        execute = self.node(new, "execute")
        self.assertEqual(execute["unit"], "dev/frontend")
        folder = Path(cycle["cycle_dir"]).relative_to(self.root) / "artifacts"
        self.assertEqual(execute["input_sources"], {
            name: {"cycle_id": cycle["cycle_id"], "path": (folder / name).as_posix()}
            for name in ("plan.md", "checklist.md")})
        R.verify_route(new, R.ROOT)
        # The open route is untouched: same nodes, same hash.
        self.assertEqual(json.loads(route_file.read_text(encoding="utf-8"))["route_hash"], route["route_hash"])

    def test_a_unit_outside_the_choices_gets_the_refusal_main_prints(self):
        route, _route_file, _cycle = self.team()
        exc = refusal(route, "execute", "qa/test")
        self.assertEqual(dict(exc.fields), {"unit": "qa/test", "route_unit": "dev/backend"})
        self.assertEqual(str(exc), "route-worker-unit-mismatch unit=qa/test route_unit=dev/backend")

    def test_routes_without_a_role_choice_keep_main_s_receipt_and_refusal(self):
        no_choice = self.compose(graph="test,report", campaign_key="k-new-role")
        no_choice_file = Path(T.L.admit_runtime_route(self.root, no_choice).route_file)
        solo, solo_file = self.route("quick")
        for route, route_file, node_id in ((no_choice, no_choice_file, "test"), (solo, solo_file, "one-shot")):
            with self.subTest(route=route["route_id"]):
                self.assertEqual(PND.new_role_route(route, agent_home=ROOT), "")
                self.assertNotIn("new_role_route", self.correct(route_file))
                sealed = self.node(route, node_id)["unit"]
                self.assertEqual(dict(refusal(route, node_id, "dev/frontend").fields),
                                 {"unit": "dev/frontend", "route_unit": sealed})
        unit = R.compose_route(
            capability=None, capability_mode=None, shape=None, graph=None, slug="unit", unit="qa/code-review",
            cwd=str(R.ROOT), artifact_root=str(self.root), spec_read="fixture", drift_verdict="fixture",
            registered_headless_evidence={"candidates": [
                {"harness": harness, "surface": "registered-headless", "transport": "headless", "status": "supported",
                 "probe_source": "fixture", "probe_time": "2026-12-07T00:00:00Z"} for harness in ("codex", "claude")]},
            unassigned=True)
        self.assertEqual(PND.new_role_route(unit, agent_home=ROOT), "")
        leg = unit["nodes"][0]
        self.assertEqual(dict(refusal(unit, leg["id"], "dev/frontend").fields),
                         {"unit": "dev/frontend", "route_unit": leg["unit"]})


class ThreeAdaptersTest(unittest.TestCase):
    """Each adapter's dispatch wrapper refuses the other role with the same filled line."""

    HARNESSES = (("claude", "adapter-default"), ("codex", "workspace-write"), ("opencode", "adapter-default"))

    def test_the_refusal_line_is_the_same_in_every_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory); repo = base / "repo"; repo.mkdir()
            for command in (["init", "-q"], ["config", "user.email", "fixture@example.com"],
                            ["config", "user.name", "Fixture"]):
                subprocess.run(["git", "-C", str(repo), *command], check=True)
            (repo / "x").write_text("x"); subprocess.run(["git", "-C", str(repo), "add", "x"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
            art = base / ".agent_reports"; art.mkdir(); jobs = base / "jobs.log"
            gate = {"spec_read": {"satisfied": True, "source": "fixture"}, "drift_verdict": "within-spec",
                    "workflow_mode": "tracked", "artifact_guard": {"satisfied": True, "source": "fixture"}}
            env = {key: value for key, value in os.environ.items()
                   if key not in {"AGENT_DISPATCH_JOBS", "AGENT_DISPATCH_ATTEMPT_ID", "AGENT_MODEL_GOVERNOR_ROOT"}
                   and not key.startswith(("AGENT_ROUTE_", "AGENT_OWNER_ROUTE_"))}
            env.update(AGENT_HOME=str(ROOT), AGENT_ARTIFACT_ROOT=str(art), AGENT_DISPATCH_JOBS=str(jobs))
            lines = {}
            for harness, sandbox in self.HARNESSES:
                dispatch = {"tuples": [{
                    "parent_harness": harness, "parent_transport": "headless", "parent_sandbox": sandbox,
                    "child_harness": harness, "launch_authority": "conductor", "status": "supported",
                    "probe_source": "fixture", "probe_time": "2026-12-07T00:00:00Z", "failure_class": "",
                    "checked_worktree": str(repo.resolve()), "failure_scope": "none",
                    "codex_command": "ok" if harness == "codex" else "not-applicable",
                    "retry_on_isolated_worktree": 0}], "native_subagent": []}
                with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT), "AGENT_DISPATCH_JOBS": str(jobs),
                                                  "AGENT_ARTIFACT_ROOT": str(art)}):
                    route = R.compile_route("autopilot-code", "dev", "standard", repo, art, signals=["shared-contract"],
                                            transport="headless", tracking="tracked", tracked_gate_evidence=gate,
                                            dispatch_evidence=dispatch)
                path = base / f"route-{harness}.json"; path.write_text(json.dumps(route))
                node = next(row for row in route["nodes"] if row["id"] == "execute")
                for unit in ("dev/frontend", "qa/test"):
                    argv = [sys.executable, str(ROOT / f"adapters/{harness}/bin/dispatch-headless.py"), "--dry-run",
                            "--worktree", str(repo), "--slug", f"{harness}-new-role", "--capability", "autopilot-code",
                            "--capability-mode", "dev", "--worker-mode", unit, "--qa", "standard",
                            "--intensity", "standard", "--dispatch-depth", "2", "--parent", "owner",
                            "--parent-harness", harness, "--parent-transport", "headless", "--parent-sandbox", sandbox,
                            "--nested-eligibility", "supported", "--eligibility-source", "fixture",
                            "--fallback-ordinal", "1", "--route-file", str(path), "--route-id", route["route_id"],
                            "--route-hash", route["route_hash"], "--route-node", "execute", "--unit", unit,
                            "--registry-digest", route["registry_digest"], "--write-scope", ";".join(node["write_scope"]),
                            "--completion-gate", node["completion_gate"], "--model-role", node["role"],
                            "--model-profile", node["model_profile"], "--jobs", str(jobs), "--log-dir", str(base / "logs")]
                    result = subprocess.run(argv, text=True, capture_output=True, env=env)
                    self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
                    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
                    self.assertEqual(fields["reason"], "route-worker-unit-mismatch")
                    if unit == "qa/test":
                        self.assertNotIn("new_role_route", fields, harness)
                        continue
                    self.assertEqual(fields["new_role_route"],
                                     PND.new_role_route(route, "execute", unit, agent_home=ROOT))
                    lines[harness] = fields["new_role_route"]
            self.assertEqual(len(set(lines.values())), 1, lines)
            self.assertIn("--graph execute:dev/frontend,impl-review,test,report --parent-cycle '<cycle>'",
                          lines["claude"])


if __name__ == "__main__":
    unittest.main()
