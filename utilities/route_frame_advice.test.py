#!/usr/bin/env python3
"""The advice line of a directly opened route: "방향 잡기 권함" (routing/prd.md R16).

Real compose and the real registry. A `solo` or `staged` route whose request shows a sign that
settling the direction first is worth it (a protected path, two or more adapters, a spec or ship
kind) gets one card line and one `frame_advice=` line. It is
advice only: the route opens the same either way. A unit route, `direct`, a framed route and a route
made from a proposal get none.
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


F = _load("framed_route_for_advice", "framed_route.test.py")
T, R = F.T, F.R
import capability_route_scope as SCOPE  # noqa: E402

ADVICE_KO = "방향 잡기 권함"
CLEAR = "Rename the helper in utilities/x.py and update its callers"
PROTECTED = "Reword the rule in core/WORKFLOW.md"
ADAPTERS = "Align adapters/claude/a.py with adapters/codex/b.py"


class FrameAdviceTest(F.FramedBase):
    def test_research_delivers_is_optional_and_sealed(self):
        for purpose in ("deliverable", "reference", None):
            route = self.route("Research topic", capability="autopilot-research",
                               capability_mode="market", delivers=purpose)
            self.assertEqual(route.get("delivers"), purpose)
            self.assertEqual(route["route_hash"], R.route_hash(route))

    def test_existing_result_path_advice_outside_hearting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assets").mkdir()
            (root / "assets/logo.svg").write_text("logo")
            route = {**self.route("assets/logo.svg를 교체", capability="autopilot-design"), "cwd": str(root)}
            self.assertEqual(SCOPE.frame_advice(route), [("result-path", "assets/logo.svg")])
            self.assertIn("--replace assets/logo.svg", SCOPE.frame_advice_reason(SCOPE.frame_advice(route),
                          SCOPE.UI_TEXT.translator()))
            self.assertEqual(SCOPE.frame_advice({**route, "capability": "autopilot-code"}), [])
            (root / "assets/logo.svg").unlink()
            (root / "assets/logo.svg").symlink_to(root / "absent")
            self.assertEqual(SCOPE.frame_advice(route), [])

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
        arguments = dict(capability="autopilot-code", shape="solo", slug="advice-fixture",
                         registered_headless_evidence=T.registered_headless(),
                         work_request={"text": text, "owner_harness": None})
        arguments.update(kw)
        return self.compose(**arguments)

    def card(self, route):
        return R.compose_card(route, include_decisions=False)

    def test_a_clear_request_gets_no_advice_and_the_card_is_unchanged(self):
        for shape in ("solo", "staged"):
            with self.subTest(shape=shape):
                route = self.route(CLEAR, shape=shape)
                self.assertEqual(SCOPE.frame_advice(route), [])
                self.assertNotIn(ADVICE_KO, self.card(route))

    def test_advice_stays_inside_a_hearting_checkout(self):
        # Another project's `core/` is its own directory, and the ship kind is not
        # Hearting's direction to settle; the same request outside a Hearting
        # checkout gets no advice line.
        protected = {**self.route(PROTECTED), "cwd": str(self.root)}
        self.assertEqual(SCOPE.frame_advice(protected), [])
        self.assertNotIn(ADVICE_KO, self.card(protected))
        ship = {**self.route(CLEAR, capability="autopilot-ship"), "cwd": str(self.root)}
        self.assertEqual(SCOPE.frame_advice(ship), [])

    def test_a_hearting_worktree_keeps_the_advice(self):
        worktree = Path(self.root) / "hearting-wt"
        for marker in ("utilities/capability-route.py", "core/WORKFLOW.md", "capabilities/README.md"):
            (worktree / marker).parent.mkdir(parents=True, exist_ok=True)
            (worktree / marker).write_text("", encoding="utf-8")
        route = {**self.route(PROTECTED), "cwd": str(worktree)}
        self.assertEqual(SCOPE.frame_advice(route), [("protected-path", "core/WORKFLOW.md")])

    def test_each_sign_adds_one_line_and_names_its_reason(self):
        cases = (
            ("protected path", PROTECTED, {}, [("protected-path", "core/WORKFLOW.md")]),
            ("two adapters", ADAPTERS, {}, [("adapters", "claude,codex")]),
            ("spec kind", CLEAR, {"capability": "autopilot-spec"}, [("capability", "autopilot-spec")]),
            ("ship kind", CLEAR, {"capability": "autopilot-ship"},
             [("capability", "autopilot-ship")]),
        )
        for shape in ("solo", "staged"):
            for name, text, extra, signals in cases:
                with self.subTest(shape=shape, case=name):
                    route = self.route(text, shape=shape, **extra)
                    self.assertEqual(SCOPE.frame_advice(route), signals)
                    advice = [line for line in self.card(route).splitlines() if ADVICE_KO in line]
                    self.assertEqual(len(advice), 1, advice)   # one line, however many signs
                    self.assertTrue(advice[0].strip().startswith(ADVICE_KO + ": "))

    def test_a_korean_particle_after_a_path_is_not_part_of_the_reason(self):
        route = self.route("core/WORKFLOW.md의 규칙 문장을 한 줄 고친다")
        self.assertEqual(SCOPE.frame_advice(route), [("protected-path", "core/WORKFLOW.md")])

    def test_a_start_approval_alone_is_not_a_sign(self):
        route = self.route(CLEAR, capability="autopilot-lab", capability_mode="setup")
        self.assertTrue(SCOPE.route_start_approvals(route))      # the card shows the approval itself
        self.assertEqual(SCOPE.frame_advice(route), [])
        self.assertNotIn(ADVICE_KO, self.card(route))

    def test_the_machine_line_and_the_card_say_the_same_reason(self):
        route = self.route(PROTECTED)
        signals = SCOPE.frame_advice(route)
        self.assertEqual(SCOPE.frame_advice_reason(signals), "protected-path:core/WORKFLOW.md")
        self.assertIn(ADVICE_KO + ": 과제에 core/WORKFLOW.md", self.card(route))

    def test_the_route_is_the_same_with_or_without_the_sign(self):
        plain = self.route(CLEAR)
        signed = self.route(PROTECTED)
        for route in (plain, signed):
            self.assertEqual((route["capability"], route["selection"]["shape"], route["effective_intensity"]),
                             ("autopilot-code", "solo", "quick"))
            self.assertEqual(route.get("human_gates") or [], plain.get("human_gates") or [])
            self.assertEqual([n["id"] for n in route["nodes"]], [n["id"] for n in plain["nodes"]])

    def test_the_other_shapes_get_no_advice(self):
        self.assertEqual(SCOPE.frame_advice(self.route(PROTECTED, shape="direct")), [])
        framed = self.compose(work_request={"text": PROTECTED, "owner_harness": None})
        self.assertEqual(SCOPE.frame_advice(framed), [])
        self.assertNotIn(ADVICE_KO, self.card(framed))

    def test_a_route_made_from_a_proposal_gets_no_advice(self):
        route = {**self.route(PROTECTED), "route_plan": {"record": "x", "leg": 0}}
        self.assertEqual(SCOPE.frame_advice(route), [])

    def test_a_route_that_carries_its_own_frame_legs_gets_no_advice(self):
        route = self.route(PROTECTED, capability="autopilot-spec", shape="staged")
        self.assertTrue(SCOPE.frame_advice(route))                  # composed without the recipe's frame pair
        leg = {"id": "frame", "worker_type": "frame", "dispatch_depth": 1, "launch_authority": "depth-0"}
        self.assertEqual(SCOPE.frame_advice({**route, "nodes": [leg, *route["nodes"]]}), [])

    def test_a_route_sealed_before_the_work_request_was_kept_gets_no_advice(self):
        route = self.route(PROTECTED)
        route = {key: value for key, value in route.items() if key != "work_request"}
        self.assertEqual(SCOPE.frame_advice(route), [])

    def test_a_screen_word_without_a_chosen_mockup_adds_one_advice_line(self):
        route = self.route("화면 레이아웃을 바꾸고 버튼을 고친다")
        self.assertTrue(SCOPE.screen_advice(route))
        line = [row for row in self.card(route).splitlines() if "화면이 바뀌는 작업" in row]
        self.assertEqual(len(line), 1)
        self.assertIn("--capability autopilot-design", line[0])
        self.assertIn("hearting show", line[0])
        self.assertIn("그대로 시작해도 됩니다", line[0])
        self.assertEqual((route["capability"], route["selection"]["shape"]), ("autopilot-code", "solo"))

    def test_screen_advice_skips_a_chosen_mockup_a_design_route_and_a_wordless_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "option.html"
            target.write_text("selected")
            chosen = self.route("화면 레이아웃을 고친다", chosen=[str(target)])
            self.assertFalse(SCOPE.screen_advice(chosen))
            self.assertNotIn("화면이 바뀌는 작업", self.card(chosen))
        design = self.route("화면 레이아웃을 고친다", capability="autopilot-design")
        self.assertFalse(SCOPE.screen_advice(design))
        self.assertNotIn("화면이 바뀌는 작업", self.card(design))
        self.assertFalse(SCOPE.screen_advice(self.route(CLEAR)))
        self.assertTrue(SCOPE.screen_advice(self.route("Redesign the screen layout")))
        # "배치" alone is batch work (배치 크기·배치 작업) more often than a screen: no advice.
        self.assertFalse(SCOPE.screen_advice(self.route("배치 크기를 고친다")))

    def _prior_fail(self, *, cwd=None, continued=False):
        routes = R.canonical_routes_dir(self.root)
        routes.mkdir(parents=True, exist_ok=True)
        prior_id = "rt-" + "1" * 16
        prior = {"route_id": prior_id, "route_hash": "sha256:" + "1" * 64,
                 "cwd": cwd or str(R.ROOT), "capability": "autopilot-code"}
        (routes / f"{prior_id}.json").write_text(json.dumps(prior))
        def row(attempt, stamp, **extra):
            meta = {"attempt_schema_version": "2", "attempt_id": attempt, "harness": "claude",
                    "worker_type": "owner", "route_node": "one-shot",
                    "route_id": prior_id, "route_hash": prior["route_hash"]}
            meta.update(extra)
            return "\t".join([stamp, "done", str(R.ROOT), str(R.ROOT), f"slug-{attempt}",
                              ",".join(f"{key}={value}" for key, value in meta.items())])
        lines = [row("att-prior", "2026-11-05T01:00:00.000000Z",
                     failure_class="fail", note="dead-worker-fail")]
        if continued:
            lines.append(row("att-prior-next", "2026-11-05T02:00:00.000000Z",
                             continues_attempt_id="att-prior"))
        with open(self.jobs, "a") as jobs:
            jobs.write("\n".join(lines) + "\n")
        return prior_id

    def test_prior_fail_card_line_names_the_correction_itself(self):
        prior_id = self._prior_fail()
        route = self.route(CLEAR)
        found = SCOPE.prior_failed_work(route)
        self.assertIsNotNone(found)
        # One scan per process per root: the card's two route readers share the same list object.
        self.assertIs(SCOPE._route_files_newest(self.root), SCOPE._route_files_newest(self.root))
        self.assertEqual(found[0], prior_id)
        self.assertIn("--attempt-id att-prior", found[1])
        card = self.card(route)
        self.assertIn(f"이 폴더의 앞 작업({prior_id})이 FAIL로 끝났습니다", card)
        self.assertIn("이어서 고치려면:", card)
        self.assertIn("새로 시작하면 검토가 처음부터 다시 돕니다", card)
        self.assertIn("그대로 시작해도 됩니다", card)
        self.assertEqual((route["capability"], route["selection"]["shape"]), ("autopilot-code", "solo"))

    def test_prior_fail_line_is_gone_once_the_work_was_continued(self):
        self._prior_fail(continued=True)
        route = self.route(CLEAR)
        self.assertIsNone(SCOPE.prior_failed_work(route))
        self.assertNotIn("FAIL로 끝났습니다", self.card(route))

    def test_prior_fail_other_folder_and_a_unit_route_get_no_line(self):
        self._prior_fail(cwd=str(self.root))
        route = self.route(CLEAR)
        self.assertIsNone(SCOPE.prior_failed_work(route))
        self.assertIsNone(SCOPE.prior_failed_work({**route, "capability": "unit"}))
        self.assertNotIn("FAIL로 끝났습니다", self.card(route))


class FrameAdviceCliTest(F.FramedBase):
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

    def test_a_sign_prints_the_line_and_the_route_still_opens(self):
        opened = self.run_cli(PROTECTED, "--capability", "autopilot-code", "--shape", "solo", language="en")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertIn("frame_advice=protected-path:core/WORKFLOW.md\n", opened.stderr)
        self.assertIn("Direction check advised: the request names core/WORKFLOW.md", opened.stderr)
        self.assertIn("route_file_written=0 explain=1", opened.stderr)
        self.assertEqual(json.loads(opened.stdout.strip().splitlines()[-1])["shape"], "solo")

    def test_the_line_follows_the_declared_language(self):
        opened = self.run_cli(PROTECTED, "--capability", "autopilot-code", "--shape", "solo", language="ko")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertIn("방향 잡기 권함: 과제에 core/WORKFLOW.md", opened.stderr)

    def test_no_sign_prints_neither_line(self):
        opened = self.run_cli(CLEAR, "--capability", "autopilot-code", "--shape", "solo", language="en")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertNotIn("frame_advice=", opened.stderr)
        self.assertNotIn("Direction check advised", opened.stderr)

    def test_a_unit_route_gets_no_advice(self):
        opened = self.run_cli(PROTECTED, "--unit", "qa/code-review", language="en")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertNotIn("frame_advice=", opened.stderr)
        self.assertNotIn("Direction check advised", opened.stderr)


if __name__ == "__main__":
    unittest.main()
