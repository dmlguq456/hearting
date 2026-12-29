#!/usr/bin/env python3
"""What a design or research route says about project files its result can replace, and the inputs it seals.

Real compose and the real registry. A `solo` or `staged` design or research route whose request names an
existing project file gets one card line and one `result-path=` line; no other card advises before the work.
`--replace`, `--chosen` and `--delivers` are sealed with the route.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


F = _load("framed_route_for_result_path", "framed_route.test.py")
T, R = F.T, F.R
import capability_route_scope as SCOPE  # noqa: E402

CLEAR = "Rename the helper in utilities/x.py and update its callers"


class ResultPathTest(F.FramedBase):
    def test_research_delivers_is_optional_and_sealed(self):
        for purpose in ("deliverable", "reference", None):
            route = self.route("Research topic", capability="autopilot-research",
                               capability_mode="market", delivers=purpose)
            self.assertEqual(route.get("delivers"), purpose)
            self.assertEqual(route["route_hash"], R.route_hash(route))

    def test_a_named_project_file_adds_one_line_and_no_other_advice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assets").mkdir()
            (root / "assets/logo.svg").write_text("logo")
            route = {**self.route("assets/logo.svg를 교체", capability="autopilot-design"), "cwd": str(root)}
            self.assertEqual(SCOPE.result_path(route), "assets/logo.svg")
            lines = [line for line in self.card(route).splitlines() if "--replace assets/logo.svg" in line]
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].strip().startswith("결과로 assets/logo.svg"))
            for other in ({"capability": "autopilot-code"}, {"route_plan": {"record": "x", "leg": 0}},
                          {"selection": {**route["selection"], "shape": "direct"}}):
                self.assertIsNone(SCOPE.result_path({**route, **other}))
            leg = {"id": "frame", "worker_type": "frame", "dispatch_depth": 1, "launch_authority": "depth-0"}
            self.assertIsNone(SCOPE.result_path({**route, "nodes": [leg, *route["nodes"]]}))
            (root / "assets/logo.svg").unlink()
            (root / "assets/logo.svg").symlink_to(root / "absent")
            self.assertIsNone(SCOPE.result_path(route))

    def test_replace_is_sealed_only_for_existing_non_symlink_project_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assets").mkdir()
            (root / "assets/logo.svg").write_text("logo")
            route = self.route("Replace logo", capability="autopilot-design", cwd=str(root),
                               replaces=["assets/logo.svg"])
            self.assertEqual(route["replaces"], ["assets/logo.svg"])
            self.assertEqual(route["route_hash"], R.route_hash(route))
            with self.assertRaises(ValueError):
                self.route("Replace logo", capability="autopilot-design", cwd=str(root),
                           replaces=["assets/../assets/logo.svg"])
            with self.assertRaises(ValueError):
                self.route("Replace logo", capability="autopilot-code", cwd=str(root),
                           replaces=["assets/logo.svg"])

    def test_chosen_is_bound_in_the_route_and_appears_in_the_worker_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "option.html"
            target.write_text("selected")
            route = self.route("Build the chosen screen", capability="autopilot-code", cwd=str(root),
                               chosen=[str(target)])
            self.assertEqual(route["chosen"][0]["match"], "outside-cycle")
            self.assertEqual(route["chosen"][0]["path"], str(target))
            self.assertEqual(route["route_hash"], R.route_hash(route))

    def route(self, text, **kw):
        arguments = dict(capability="autopilot-code", shape="solo", slug="result-path-fixture",
                         registered_headless_evidence=T.registered_headless(),
                         work_request={"text": text, "owner_harness": None})
        arguments.update(kw)
        return self.compose(**arguments)

    def card(self, route):
        return R.compose_card(route, include_decisions=False)


class ResultPathCliTest(F.FramedBase):
    def run_cli(self, text, *extra, language=None):
        brief = Path(self._tmp.name) / "brief.md"
        brief.write_text(text + "\n", encoding="utf-8")
        evidence = Path(self._tmp.name) / "headless.json"
        evidence.write_text(json.dumps(T.registered_headless()), encoding="utf-8")
        home = Path(self._tmp.name) / "home"
        env = {**F.clean_environment(), "AGENT_HOME": str(R.ROOT), "AGENT_DISPATCH_JOBS": str(self.jobs),
               "FLEET_ROUTE_CHAIN_DIR": str(Path(self._tmp.name) / "chains"), "HOME": str(home),
               "XDG_CONFIG_HOME": str(home / "xdg"), "CLAUDE_CONFIG_DIR": str(home / "claude")}
        env.pop("FLEET_NOW_LANG", None)
        if language:
            env["FLEET_NOW_LANG"] = language
        return subprocess.run(
            [sys.executable, str(HERE / "capability-route.py"), "compose", "--cwd", str(R.ROOT),
             "--artifact-root", str(self.root), "--spec-read", "fixture", "--prompt-file", str(brief),
             "--registered-headless-evidence", str(evidence), "--unassigned", "--explain", *extra],
            text=True, capture_output=True, env=env, check=False)

    def test_the_machine_line_carries_its_own_name_and_the_route_still_opens(self):
        opened = self.run_cli("Redraw utilities/route_plan.py as a figure", "--capability", "autopilot-design",
                              "--shape", "solo", language="en")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertIn("\nresult-path=utilities/route_plan.py\n", "\n" + opened.stderr)
        self.assertIn("to replace utilities/route_plan.py with the result, use --replace", opened.stderr)
        self.assertIn("route_file_written=0 explain=1", opened.stderr)
        self.assertEqual(json.loads(opened.stdout.strip().splitlines()[-1])["shape"], "solo")

    def test_a_request_that_names_no_file_prints_neither_line(self):
        opened = self.run_cli(CLEAR, "--capability", "autopilot-code", "--shape", "solo", language="en")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertNotIn("result-path=", opened.stderr)
        self.assertNotIn("--replace", opened.stderr)


if __name__ == "__main__":
    unittest.main()
