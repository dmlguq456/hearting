#!/usr/bin/env python3
"""The units a unit route opens past the read-only ones, and its `stage` legs (W design §4.4, fragment B).

A unit whose head says `writes: output` (it writes only the output folder its node gives it) opens as a unit
route like a read-only unit; a unit that writes the source is still refused, naming the solo form. A unit whose
head says `worker_type: stage` starts as the unit route's one depth-1 leg, and only there. Real compose, real
route files and real unit heads; the loopback-model runs are `harness_behavior_cases_unit_writes.py`.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import copy
import importlib.util
import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


U = _load("unit_route_launch_for_writes", HERE / "unit_route_launch.test.py")
RU = _load("route_unit_for_writes", HERE / "route_unit.test.py")
NSR = _load("native_subagent_redirect_for_writes", HERE / "native_subagent_redirect.test.py")
OWNER = _load("dispatch_owner_for_writes", HERE / "dispatch-owner.py")
REWAKE = _load("dispatch_owner_rewake_for_writes", ROOT / "hooks" / "dispatch-owner-rewake.py")
CHECK = _load("check_unit_config_for_writes", ROOT / "tools" / "check-unit-config.py")
F, R, T, W = U.F, U.R, U.T, U.W
import capability_topology as CT  # noqa: E402
import dispatch_contract_rows as ROWS  # noqa: E402
import route_parent_close as CLOSE  # noqa: E402
import worker_bootstrap as WB  # noqa: E402
from capability_route_worktree import _isolates_worktree  # noqa: E402

# Design 4.1 #4: the units that write only their own output folder.
OUTPUT_WRITERS = {"material/browser-fetch", "material/pdf-extract", "material/web-image-search",
                  "research/research-survey", "editorial/report"}
# Scene 3: units that write the source (or the person's documents, papers, memory) stay refused.
SOURCE_WRITERS = ("dev/backend", "design/maker", "editorial/polish", "editorial/write", "editorial/translate",
                  "material/figure-gen", "material/data-script", "ops/session-tidy-memory", "plan/plan-author")
OUTPUT_LINE = re.compile(r"^Your output folder is (/\S+)/: the unit text's `\{output_dir\}`, `\{out_dir\}` and "
                         r"assigned artifact path all mean it\. Name each file you made by its path in your report\.$",
                         re.MULTILINE)
CALLER = "att-" + "a" * 32


def field_for(unit):
    """The `--field` a unit without a default field needs (the head's own field otherwise)."""
    return None if CT._unit_frontmatter(unit)["field"] else "research"


class WritesHeadTest(unittest.TestCase):
    def test_the_five_heads_and_no_other_say_writes_output(self):
        heads = {unit: CT._unit_frontmatter(unit) for unit in CT.unit_names()}
        self.assertEqual({unit for unit, head in heads.items() if head.get("writes") is not None}, OUTPUT_WRITERS)
        for unit in OUTPUT_WRITERS:
            self.assertEqual((heads[unit]["writes"], heads[unit]["read_only"]), ("output", "false"), unit)

    def test_writes_is_output_alone_and_only_beside_read_only_false(self):
        # Scene 5: the topology reader and check-unit-config refuse a contradicting head the same way.
        head = ("---\nunit: material/pdf-extract\nfamily: material\nrole: fast tool worker\nworker_type: support\n"
                "floor: near-zero\nread_only: {ro}\n{writes}stance: none\nio:\n  verdict: [SUCCESS, PARTIAL, FAIL]\n"
                "  return: _shared/dual-io.md\n---\n\n# Unit: material/pdf-extract\n")
        cases = (("false", "writes: output\n", True), ("false", "", True), ("true", "", True),
                 ("true", "writes: output\n", False), ("false", "writes: source\n", False), ("false", "writes: \n", False))
        tmp = Path(tempfile.mkdtemp(prefix="writes-head-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        for read_only, writes, accepted in cases:
            text = head.format(ro=read_only, writes=writes)
            with self.subTest(read_only=read_only, writes=writes):
                path = tmp / "material" / "pdf-extract.md"
                path.parent.mkdir(exist_ok=True)
                path.write_text(text, encoding="utf-8")
                violations = []
                with mock.patch.object(CHECK, "rel", side_effect=str):
                    CHECK.check_unit_file(path, violations)
                said = [v for v in violations if ": writes '" in v]
                if accepted:
                    self.assertEqual(CT._parse_unit_frontmatter("material/pdf-extract", text)["read_only"], read_only)
                    self.assertEqual(said, [])
                else:
                    with self.assertRaisesRegex(CT.TopologyError, "writes is only `output`, and only with read_only: false"):
                        CT._parse_unit_frontmatter("material/pdf-extract", text)
                    self.assertEqual(len(said), 1, violations)

    def test_a_review_node_still_needs_a_read_only_unit(self):
        # Scene 6: `writes: output` does not mean read-only; a review node keeps refusing such a unit.
        registry = copy.deepcopy(CT.load_registry())
        CT.validate_registry(registry)
        review = {**CT._unit_frontmatter("qa/code-review"), "read_only": "false", "writes": "output"}
        with CT._unit_contract_view({"qa/code-review": review}), \
                self.assertRaisesRegex(CT.TopologyError, "review-worker unit qa/code-review must declare read_only: true"):
            CT.validate_registry(registry)


class WritesComposeTest(F.FramedBase):
    def unit(self, unit, **kw):
        arguments = dict(capability=None, capability_mode=None, shape=None, graph=None, slug="writes-fixture",
                         cwd=R.ROOT, artifact_root=self.root, spec_read="fixture", campaign_key="writes-key",
                         unit=unit, registered_headless_evidence=T.registered_headless())
        arguments.update(kw)
        return R.compose_route(**arguments)

    run_cli = RU.UnitCliTest.run_cli

    def routes(self):
        return sorted((Path(self.root) / ".runtime" / "routes").glob("rt-*.json"))

    def test_explain_opens_a_writing_unit_as_one_leg_in_its_own_folder(self):
        # Scene 1.
        opened = self.run_cli("--unit", "material/pdf-extract", "--field", "research", "--explain")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        explained = json.loads(opened.stdout.strip().splitlines()[-1])
        self.assertEqual((explained["capability"], explained["shape"]), ("unit", "solo"))
        self.assertEqual([(n["id"], n["unit"], n["dispatch_depth"], n["terminal"]) for n in explained["nodes"]],
                         [("unit", "material/pdf-extract", 1, True)])
        self.assertIn("\n  field research (explicit)\n", opened.stderr)
        route = self.unit("material/pdf-extract", field="research")
        node, = route["nodes"]
        self.assertEqual((node["write_scope"], node["commit_expected"], node["worker_type"]),
                         (["units/unit/**"], False, "support"))
        self.assertFalse(_isolates_worktree(route))                 # no new worktree: it reads the caller's
        self.assertEqual(route["cwd"], str(R.ROOT))

    def test_each_of_the_five_seals(self):
        # Scene 2: research-survey names its own field; the others take `--field`.
        for unit in sorted(OUTPUT_WRITERS):
            with self.subTest(unit=unit):
                route = self.unit(unit, field=field_for(unit))
                node, = route["nodes"]
                self.assertEqual((route["capability"], node["unit"], node["write_scope"]),
                                 ("unit", unit, ["units/unit/**"]))
                self.assertEqual(node["worker_type"], CT._unit_frontmatter(unit)["worker_type"])
                R.verify_route(json.loads(json.dumps(route)), R.ROOT)
        route = self.unit("research/research-survey")
        self.assertEqual((route["field"], route["field_source"]), ("research", "preset"))

    def test_a_unit_that_writes_the_source_is_refused_naming_the_solo_form(self):
        # Scene 3: nothing is sealed, and the refusal says how to open the work instead.
        for unit in SOURCE_WRITERS:
            with self.subTest(unit=unit):
                with self.assertRaises(ValueError) as refused:
                    self.unit(unit, field="code")
                message = str(refused.exception)
                self.assertTrue(message.startswith(f"compose-unit-writes:{unit} (this unit writes; a unit route opens "
                                                   "read-only"), message)
                self.assertIn("--shape solo --capability", message)
                done = self.run_cli("--unit", unit, "--field", "code")
                self.assertEqual(done.returncode, 64, done.stderr)
                self.assertIn(f"capability-route: compose-unit-writes:{unit} ", done.stderr)
        self.assertEqual(self.routes(), [])

    def test_stages_lists_the_five_as_writing_their_own_folder(self):
        # Scene 4.
        shown = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "stages", "--capability", "unit"],
                               text=True, capture_output=True, check=False)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        node = shown.stdout.splitlines()[1]
        choices = node.split("unit_choices=", 1)[1].split(" ", 1)[0].split(",")
        for unit in OUTPUT_WRITERS:
            self.assertIn(unit, choices)
            self.assertRegex(node, re.escape(unit) + r"=[a-z -]+ \(writes its own folder\)")
        for unit in SOURCE_WRITERS:
            self.assertNotIn(unit, choices)
        self.assertIn("general/explore=other,", node)                  # a read-only unit reads as before
        self.assertNotIn("general/explore=other (writes", node)
        self.assertIn("analysis/analyze=needs --field,", node)


class FirstInstructionTest(U.UnitLegBase):
    """Scene 7: a `writes: output` leg is told its folder once; a read-only leg's instruction is unchanged."""

    LEGS = (("material/pdf-extract", "support", "fast tool worker"),
            ("editorial/report", "stage", "deep editor"),
            ("general/explore", "support", "fast tool worker"),
            ("qa/code-review", "review", "fast reviewer"),
            ("analysis/analyze", "stage", "deep maker"))

    def prompts(self, unit, worker_type, role):
        """The leg's first instruction, and the same instruction as it was before the folder line existed."""
        route, path = self.unit_route(unit=unit, field=field_for(unit))
        adapter = U.UnitPromptTest.adapter(self)
        args = argparse.Namespace(
            capability="unit", capability_mode="default", worker_mode=unit, qa="quick", intensity="quick",
            dispatch_depth=1, worker_type=worker_type, attempt_id="att-x", assigned_contract="unit", route_node="unit",
            route_file=str(path), route_id=route["route_id"], owner_route_binding=None, model_role=role,
            model_profile="light", resolved_model_settings={}, parent_slug=None, parent_session_id=None,
            capability_owner="unit", owner_harness="claude", worktree=route["cwd"], artifact_root=route["artifact_root"],
            unit=unit, runtime_dir="", raw_data_dir="", parent_attempt_id=None, route_hash=route["route_hash"],
            launch_head="0" * 40, diff_attribution=None)
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text("")
        env = dict(T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))
        with mock.patch.dict(os.environ, env), mock.patch.object(
                adapter.DISPATCH_MAIN, "dispatch_metadata_prompt", return_value="Dispatch metadata:\n- unit: x\n"):
            prompt = adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, U.BRIEF)
            with mock.patch.object(WB, "unit_output_folder_prompt", return_value=""):
                return prompt, adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, U.BRIEF)

    def test_only_a_writing_leg_is_told_its_folder_and_once(self):
        for unit, worker_type, role in self.LEGS:
            with self.subTest(unit=unit):
                prompt, before = self.prompts(unit, worker_type, role)
                folders = OUTPUT_LINE.findall(prompt)
                if unit in OUTPUT_WRITERS:
                    self.assertEqual(len(folders), 1, prompt[-1500:])
                    self.assertTrue(folders[0].endswith("/units/unit"), folders[0])
                    self.assertIn(f'"{folders[0]}/**"', prompt)             # the node's declared scope says the same
                    self.assertEqual(prompt.replace(OUTPUT_LINE.search(prompt).group(0) + "\n", "", 1), before)
                    self.assertLess(prompt.index("This node's declared scope:"), prompt.index("Your output folder is"))
                else:
                    self.assertEqual(folders, [])
                    self.assertNotIn("Your output folder is", prompt)
                    self.assertEqual(prompt, before)                        # byte for byte what it was

    def test_the_line_needs_the_head_and_a_resolved_folder(self):
        scope = WB.NodeScope(output_dir="/o/cycle", worktree_dir="/w", outputs=("units/unit/report.md",),
                             write_scope=("units/unit/**",), source="env")
        self.assertIn("Your output folder is /o/cycle/units/unit/:", WB.unit_output_folder_prompt(ROOT, "material/pdf-extract", scope))
        self.assertEqual(WB.unit_output_folder_prompt(ROOT, "general/explore", scope), "")
        self.assertEqual(WB.unit_output_folder_prompt(ROOT, None, scope), "")
        unresolved = scope._replace(output_dir=None)
        self.assertEqual(WB.unit_output_folder_prompt(ROOT, "material/pdf-extract", unresolved), "")


class StageLegStartTest(U.UnitLegBase):
    """A `stage` unit starts as a unit route's leg (it was refused `owner-tuple-required`); nowhere else."""

    def parse(self, *argv):
        with mock.patch.dict(os.environ, {}, clear=True):
            return OWNER._parse([*argv, "--prompt-text", "probe"])

    def test_the_stage_units_start_as_the_unit_route_leg(self):
        for unit, field in (("analysis/analyze", "code"), ("research/research-survey", None), ("editorial/report", "docs")):
            with self.subTest(unit=unit):
                _route, path = self.unit_route(unit=unit, field=field)
                _, values, forwarded, _, derived = self.parse("--start", "--route-evidence", str(path),
                                                              "--route-node", "unit")
                self.assertEqual((values["--worker-type"], values["--unit"], values["--dispatch-depth"],
                                  values["--capability"]), ("stage", unit, "1", "unit"))
                self.assertIn("--worker-type", derived)

    def test_a_stage_outside_a_unit_route_leg_stays_refused(self):
        _route, path = self.unit_route(unit="analysis/analyze", field="code")
        tmp = Path(tempfile.mkdtemp(prefix="stage-leg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        other = json.loads(path.read_text(encoding="utf-8"))
        other["capability"] = "autopilot-code"                       # the same depth-0 stage node, not a unit route
        team = tmp / "route.json"
        team.write_text(json.dumps(other), encoding="utf-8")
        explicit = ["--worktree", "/w", "--slug", "s", "--capability", "unit", "--capability-mode", "default",
                    "--intensity", "quick", "--dispatch-depth", "1", "--assigned-contract", "unit", "--owner", "unit",
                    "--model-profile", "light", "--worker-type", "stage", "--unit", "analysis/analyze"]
        for argv in (["--start", "--route-evidence", str(team), "--route-node", "unit"],
                     ["--start", *explicit],                                         # route-free
                     ["--start", *explicit, "--route-evidence", str(path), "--route-node", "unit"]):  # typed, not sealed
            with self.subTest(argv=argv):
                with self.assertRaises(OWNER.OwnerError) as refused:
                    self.parse(*argv)
                self.assertEqual(str(refused.exception), "owner-tuple-required")

    def test_the_claude_parent_is_woken_by_a_stage_leg_of_a_route_only(self):
        leg = {"worker_type": "stage", "route_id": "rt-x", "route_node": "unit", **REWAKE.REGISTRY_DEPTH1_START}
        self.assertTrue(REWAKE._row_is_depth1_waited(leg))
        self.assertFalse(REWAKE._row_is_depth1_waited({**leg, "route_id": ""}))
        self.assertFalse(REWAKE._row_is_depth1_waited({**leg, "worker_type": "conductor"}))
        self.assertEqual(REWAKE.REGISTRY_DEPTH1_START["dispatch_depth"], "1")      # a depth-2 stage never matches


class CalledWritingLegTest(U.UnitLegBase):
    """Scene 9: a worker's `material/pdf-extract` leg stands below it and stops with it, as a lookup leg does."""

    def test_the_leg_names_its_caller_and_is_stopped_with_it(self):
        route, path = self.unit_route(unit="material/pdf-extract", field="research")
        args = type("Args", (), dict(attempt_id=W.attempt_id(route, "unit"), capability="unit", dispatch_depth=1,
                                     route_file=str(path), route_node="unit"))()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": CALLER}):
            self.assertEqual(ROWS.caller_attempt_receipt(args), f",caller_attempt_id={CALLER}")
        leg = W.attempt_id(route, "unit")
        rows = {CALLER: (["t", "done", "/r", "/w", "caller", ""], {"attempt_id": CALLER}),
                leg: (["t", "open", "/r", "/w", "leg", ""], {"attempt_id": leg, "caller_attempt_id": CALLER})}
        self.assertEqual(CLOSE._owned_attempts(None, rows, CALLER), {CALLER, leg})
        self.assertEqual(route["nodes"][0]["write_scope"], ["units/unit/**"])     # its own folder, not the caller's


class NativeCallTest(NSR.Base):
    """Scenes 11 and 12: the hook is unchanged; a native call that asks for files still gets the read-only lookup."""

    PAYLOAD = NSR.claude(subagent_type="general-purpose", description="Fetch the PDFs", prompt="이 PDF들을 받아 와")
    LINE = ("Started as Hearting unit route rt-0123456789abcdef (general/explore, balanced, no record). Its answer, or "
            "what stopped it, comes back to this session as a completion notice. Do not call it again; go on with other "
            "work or end the turn.")

    def setUp(self):
        super().setUp()
        self.dir = Path(tempfile.mkdtemp(prefix="nsr-writes-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "capability-route.py").write_text(NSR.FAKE_ROUTE)
        self.record = self.dir / "record.jsonl"
        for patcher in (mock.patch.object(NSR.redirect, "UTILITIES", self.dir),
                        mock.patch.dict(os.environ, {"FAKE_RECORD": str(self.record), "FAKE_MODE": "running"}),
                        mock.patch.object(NSR.redirect, "require_shipped_definition", return_value=None),
                        mock.patch.object(NSR.redirect, "require_sole_decision", return_value=None),
                        mock.patch.object(NSR.redirect, "caller", return_value="session")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def hook(self, payload):
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            self.assertEqual(NSR.redirect.main(["--claude"], io.StringIO(json.dumps(payload))), 0)
        return out.getvalue()

    def test_a_call_that_asks_for_files_is_the_read_only_lookup_byte_for_byte(self):
        printed = self.hook(self.PAYLOAD)
        self.assertEqual(printed, json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": self.LINE}},
            ensure_ascii=False, separators=(",", ":")) + "\n")
        record, = [json.loads(line) for line in self.record.read_text().splitlines()]
        self.assertEqual(record["argv"][:6], ["compose", "--start", "--unit", "general/explore", "--profile", "balanced"])
        self.assertNotIn("material/pdf-extract", " ".join(record["argv"]))

    def test_a_worktree_call_runs_natively(self):
        self.assertEqual(self.hook({**self.PAYLOAD, "tool_input": {**self.PAYLOAD["tool_input"], "isolation": "worktree"}}), "")
        self.assertFalse(self.record.exists())


if __name__ == "__main__":
    unittest.main()
