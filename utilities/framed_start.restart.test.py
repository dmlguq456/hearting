#!/usr/bin/env python3
"""What a framed route's first leg inherits (pins, leg plan, extra stages) and restart at each
boundary of the settle transaction. The shared setup is in framed_start_fixture.py."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from framed_start_fixture import (  # noqa: E402,F401
    CODE_STAGED, DIRECT, FI, fixture_git, OwnCheckout, owner_observation, P, patch_split, PinnedStartBase,
    R, REAL_PROPOSAL_READINESS, RP, split_patch, StartBase, T, W,
)


class LegPlanTest(StartBase):
    """The plan fields the frame wrote reach the owner and every stage worker, sealed, never copied."""

    PLANNED = {**CODE_STAGED, "done_when": ["the abort tests pass", {"text": "latency report written",
                                                                     "check": "test -f reports/latency.md"}],
               "verify": "run the abort tests and compare the median", "hands_over": ["reports/latency.md"]}

    def planned_leg(self):
        self.set_briefs(self.PLANNED, self.PLANNED)
        self.set_interview({"legs": [self.PLANNED]})
        self.settle()
        (path,) = self.leg_routes()
        return json.loads(path.read_text(encoding="utf-8"))

    def test_the_leg_plan_and_the_adopted_brief_are_read_from_the_sealed_decision(self):
        route = self.planned_leg()
        plan = RP.leg_plan(route)
        self.assertEqual([item["id"] for item in plan["leg"]["done_when"]], ["d1", "d2"])
        self.assertEqual(plan["leg"]["verify"], "run the abort tests and compare the median")
        self.assertTrue(plan["adopted_brief"].endswith("shards/frame/direction-brief.md"))
        task = self.leg_calls[0][self.leg_calls[0].index("--prompt-text") + 1]
        self.assertIn("frame/direction-brief.md (sha256", task)
        self.assertIn("adopted direction: the person chose this brief's route", task)
        self.assertIsNone(RP.leg_plan({**route, "route_plan": None}))

    def test_sixteen_parallel_slices_survive_selection_and_first_leg_card_without_graph_changes(self):
        parallel = [f"slice {index:02d}" for index in range(16)]
        planned = {**CODE_STAGED, "parallel": parallel}
        self.set_briefs(planned, planned)
        self.set_interview({"legs": [planned]})
        notice = io.StringIO()
        with contextlib.redirect_stderr(notice):
            self.settle()

        record = self.record()
        decision = record["decision"]
        self.assertEqual(decision["proposal"]["legs"][0]["parallel"], parallel)
        self.assertFalse(any("ignored:legs[0].parallel" in note
                             for row in decision["proposals"] for note in row.get("read_notes", [])))
        route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        self.assertEqual(RP.leg_plan(route)["leg"]["parallel"], parallel)
        self.assertEqual([node["id"] for node in route["nodes"]], ["plan", "execute", "test", "report"])
        card_lines = [line.strip() for line in notice.getvalue().splitlines()
                      if line.strip().startswith("승인된 분할:")]
        self.assertEqual(len(card_lines), 1)
        self.assertIn("slice 00 · slice 01 · slice 02", card_lines[0])
        self.assertIn("외 13개(route·owner 지시문에 전부)", card_lines[0])
        self.assertNotIn("slice 03", card_lines[0])

        planned_graph = ([ (node["id"], node.get("depends_on")) for node in route["nodes"] ],
                         route.get("human_gates"), route.get("parallel_groups"))
        self.tearDown()
        self.setUp()
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        self.settle()
        baseline = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        baseline_graph = ([(node["id"], node.get("depends_on")) for node in baseline["nodes"]],
                          baseline.get("human_gates"), baseline.get("parallel_groups"))
        self.assertEqual(planned_graph, baseline_graph)

    def test_owner_and_verification_prompts_carry_the_plan_and_the_items_file(self):
        import worker_bootstrap as WB
        route = self.planned_leg()
        owner = WB.plan_leg_prompt(route, None)
        self.assertIn("- d1: the abort tests pass", owner)
        self.assertIn("- d2: latency report written (check: `test -f reports/latency.md`)", owner)
        self.assertIn("Verify: run the abort tests and compare the median", owner)
        self.assertNotIn("items.json", owner)
        test_node = next(n["id"] for n in route["nodes"] if str(n.get("unit") or "").startswith("qa/"))
        primary = str(self.root / "test-report.md")
        with mock.patch.object(RP, "leg_plan", wraps=RP.leg_plan) as read_plan:
            verifier = WB.plan_leg_prompt(route, test_node, primary)
        self.assertEqual(read_plan.call_count, 1)
        self.assertIn(f"`{primary}.items.json`", verifier)
        self.assertIn('"route_id": "' + route["route_id"] + '"', verifier)
        self.assertEqual(WB.plan_leg_prompt({**route, "route_plan": None}, test_node), "")

    def test_the_items_file_is_read_against_the_sealed_ids(self):
        route = self.planned_leg()
        artifact = self.root / "test-report.md"
        artifact.write_text("report\n", encoding="utf-8")
        sidecar = RP.leg_items_path(artifact)
        write = lambda items, **extra: sidecar.write_text(json.dumps(
            {"schema": "leg_items_v1", "route_id": route["route_id"], "node": "test", "attempt_id": "att-1",
             "items": items, **extra}), encoding="utf-8")
        self.assertIsNone(RP.read_leg_items(route, artifact))                      # no file: cannot judge
        write([{"id": "d1", "state": "met", "note": "ok"}, {"id": "d2", "state": "unknown"}])
        self.assertEqual(RP.read_leg_items(route, artifact),
                         {"ids": ["d1", "d2"], "unmet": ["d2"], "states": {"d1": "met", "d2": "unknown"},
                          "node": "test", "attempt_id": "att-1"})
        write([{"id": "d1", "state": "met"}])                                      # a left-out id is unmet
        self.assertEqual(RP.read_leg_items(route, artifact)["unmet"], ["d2"])
        for items, extra in (([{"id": "d3", "state": "met"}], {}), ([{"id": "d1", "state": "done"}], {}),
                             ([{"id": "d1", "state": "met"}, {"id": "d1", "state": "met"}], {}),
                             ([{"id": "d1", "state": "met"}], {"route_id": "rt-other"})):
            with self.subTest(items=items, extra=extra):
                write(items, **extra)
                self.assertIsNone(RP.read_leg_items(route, artifact))


class BlockedProgressTest(LegPlanTest):
    """RA-5: BLOCKED rounds that shrink the leg's unmet items are progress, not a stalled node."""

    def blocked_round(self, route, number, unmet, *, attempt=None, node="test", items=True):
        attempt = attempt or f"att-test-{number}"
        output = self.root / "rounds" / f"r{number}"
        output.mkdir(parents=True, exist_ok=True)
        artifact = output / "test-report.md"
        artifact.write_text("report\n", encoding="utf-8")
        if items:
            RP.leg_items_path(artifact).write_text(json.dumps({
                "schema": "leg_items_v1", "route_id": route["route_id"], "node": node, "attempt_id": attempt,
                "items": [{"id": i, "state": "unmet" if i in unmet else "met"} for i in ("d1", "d2")]}),
                encoding="utf-8")
        log = output / "worker.log"
        events = [{"type": "item.completed", "item": {"type": "agent_message",
                   "text": f"artifact: {artifact}\nverdict: BLOCKED\nblocker: items left"}},
                  {"type": "turn.completed"}]
        log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return ("done", {"attempt_id": f"att-test-{number}", "note": "dead-worker-blocked", "failure_class": "blocked",
                         "worker_type": "stage", "route_node": "test", "log_file": str(log),
                         "artifact_root": str(self.root)})

    def budget(self, route, rows, **node_fields):
        import review_round_cap as RC
        node = {**next(n for n in route["nodes"] if n["id"] == "test"), **node_fields}
        # The worker's artifact root, as the runtime that launched it names it.
        with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_ROOT": str(self.root)}):
            return RC.round_budget(route, node, rows)

    def test_shrinking_unmet_items_keep_the_node_going_and_a_stall_still_binds_it(self):
        route = self.planned_leg()
        shrinking = [self.blocked_round(route, 1, {"d1", "d2"}), self.blocked_round(route, 2, {"d2"})]
        budget = self.budget(route, shrinking)
        self.assertEqual((budget.state, budget.verdictless_streak, budget.progress_reset), ("admit", 1, True))
        stalled = shrinking + [self.blocked_round(route, 3, {"d2"})]
        self.assertEqual(self.budget(route, stalled).state, "verdictless-bound")
        grown = [self.blocked_round(route, 1, {"d2"}), self.blocked_round(route, 2, {"d1", "d2"})]
        self.assertEqual(self.budget(route, grown).state, "verdictless-bound")

    def test_items_that_cannot_be_judged_keep_the_two_in_a_row_rule(self):
        route = self.planned_leg()
        for label, second in (("no file", self.blocked_round(route, 2, set(), items=False)),
                              ("another attempt", self.blocked_round(route, 2, set(), attempt="att-other")),
                              ("another node", self.blocked_round(route, 2, set(), node="review"))):
            with self.subTest(label):
                rows = [self.blocked_round(route, 1, {"d1", "d2"}), second]
                self.assertEqual(self.budget(route, rows).state, "verdictless-bound")
        # A row that names no worker type reads as its node's: a review's FAIL is no verdict.
        bare = lambda row: (row[0], {k: v for k, v in row[1].items() if k != "worker_type"})
        failed = ("done", {"attempt_id": "att-test-9", "note": "dead-worker-fail", "failure_class": "fail",
                           "route_node": "test"})
        rows = [bare(self.blocked_round(route, 1, {"d1", "d2"})), failed, bare(self.blocked_round(route, 2, {"d2"}))]
        self.assertEqual(self.budget(route, rows, kind="review-worker").state, "verdictless-bound")
        planless = {**route, "route_plan": None}
        rows = [self.blocked_round(route, 1, {"d1", "d2"}), self.blocked_round(route, 2, {"d2"})]
        self.assertEqual(self.budget(planless, rows).state, "verdictless-bound")


class PlanExtraStageTest(StartBase):
    """A plan's extra stage is a real node shaped on a catalog stage, with that stage's gate and budget."""

    EXTRA = {**CODE_STAGED, "extra_stages": [{"id": "measure", "unit": "qa/test", "after": "test",
                                              "verify": "run the latency script three times"}]}

    def leg_route(self, leg):
        self.set_briefs(leg, leg)
        self.set_interview({"legs": [leg]})
        result = self.settle()
        paths = self.leg_routes()
        self.assertEqual(len(paths), 1, json.dumps(self.record()["decision"].get("proposals"), default=str)[:3000])
        (path,) = paths
        return json.loads(path.read_text(encoding="utf-8"))

    def test_the_extra_stage_runs_after_its_stage_with_the_templates_gate_budget_and_own_files(self):
        import review_round_cap as RC
        route = self.leg_route(self.EXTRA)
        ids = [n["id"] for n in route["nodes"]]
        self.assertEqual(ids[ids.index("test") + 1], "plan-measure")
        nodes = {n["id"]: n for n in route["nodes"]}
        measure, test = nodes["plan-measure"], nodes["test"]
        self.assertEqual((measure["unit"], measure["kind"], measure["completion_gate"]),
                         (test["unit"], test["kind"], test["completion_gate"]))
        self.assertEqual(measure["plan_stage"], {"id": "measure", "template": "test",
                                                 "verify": "run the latency script three times"})
        self.assertEqual(measure["depends_on"], ["test"])
        self.assertIn("plan-measure", nodes["report"]["depends_on"])
        self.assertTrue(all("parts/plan/measure/" in out for out in measure["outputs"]), measure["outputs"])
        self.assertTrue(all("parts/plan/measure" in scope for scope in measure["write_scope"]))
        self.assertTrue(RC.is_round_capped_node(measure))                  # same budget as the stage it copies
        self.assertEqual(R.verify_route(json.loads(json.dumps(route)))["route_id"], route["route_id"])
        import worker_bootstrap as WB
        self.assertIn("run the latency script three times", WB.plan_leg_prompt(route, "plan-measure"))

    def test_an_extra_stage_that_cannot_be_shaped_or_placed_is_left_out_and_named(self):
        leg = {**CODE_STAGED, "extra_stages": [{"id": "x", "unit": "no/such-unit", "after": "test"},
                                               {"id": "y", "unit": "qa/test", "after": "report"},
                                               {"id": "z", "unit": "qa/test", "after": "nowhere"},
                                               # an approval-gated stage (deploy, full-run...) is never a template
                                               {"id": "w", "unit": "_kernel/resource", "after": "test"},
                                               # a stage that changes the source would land after the last check
                                               {"id": "patch", "unit": "dev/backend", "after": "test"}]}
        route = self.leg_route(leg)
        self.assertFalse([n for n in route["nodes"] if n.get("plan_stage")])
        row = next(r for r in self.record()["decision"]["proposals"] if r["node"] == "frame")
        self.assertEqual(sorted(note for note in row["read_notes"] if note.startswith("extra-stage")),
                         ["extra-stage-not-compiled:patch", "extra-stage-not-compiled:w", "extra-stage-not-compiled:x",
                          "extra-stage-not-compiled:y", "extra-stage-not-compiled:z"])


class SelectionPinInheritanceTest(PinnedStartBase):
    """The compose-time pins reach the leg the frame proposes and starts (defect 1)."""

    def first_leg(self):
        (leg_path,) = self.leg_routes()
        return json.loads(leg_path.read_text(encoding="utf-8"))

    def test_start_pin_changes_reach_the_selected_leg_and_owner_launch(self):
        import route_authority as RA
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        before = self.path.read_bytes()
        with patch_split(R, "_pin_change_probe", return_value=([], [])), \
                mock.patch.object(RA, "caller_identity", return_value=("claude", "parent")):
            changed = R._change_pins(self.route, self.jobs, ["owner=codex", "worker=codex"])
        self.assertTrue(changed["changed"])
        # The frame checked Claude; composing the pinned Codex leg checks its
        # conductor too. Keep that probe independent of installed CLIs.
        checked = {"tuples": [T.nested("codex", "codex")],
                   "candidates": T.registered_headless()["candidates"]}
        with patch_split(R, "_compose_readiness", return_value=checked) as probe:
            result = self.settle()
        self.assertEqual(probe.call_args.args[2], "codex")
        leg = self.first_leg()
        self.assertIn(checked["tuples"][0], leg["dispatch_evidence"]["tuples"])
        self.assertEqual(leg["selection_pins"]["owner"]["harness"], "codex")
        self.assertEqual(leg["selection_pins"]["worker"]["harness"], "codex")
        self.assertEqual(leg["selection_pins"]["frame"]["harness"], "claude")
        self.assertEqual(leg["work_request"]["owner_harness"], "codex")
        self.assertEqual({n["harness_affinity"] for n in leg["nodes"] if n.get("dispatch_depth") == 2}, {"codex"})
        self.assertEqual(len(self.leg_calls), 1, result)
        command = self.leg_calls[-1]
        self.assertEqual(command[command.index("--adapter") + 1], "codex", result)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(RP.frame_selection_pins(self.record()["decision"], self.root),
                         RA.selection_pin_rows(self.route))

    def test_the_first_staged_leg_seals_the_frames_pins_and_every_worker_follows_the_worker_pin(self):
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        self.settle()
        leg = self.first_leg()
        self.assertEqual(leg["selection_pins"], self.route["selection_pins"])
        workers = [n for n in leg["nodes"] if n.get("dispatch_depth") == 2]
        self.assertTrue(workers)
        self.assertEqual({n["harness_affinity"] for n in workers}, {"claude"})
        for node in workers:
            self.assertEqual(node["harness_policy"]["primary"][0], "claude", node["id"])
        self.assertEqual(leg["work_request"]["owner_harness"], "claude")
        R.verify_route(json.loads(json.dumps(leg)), R.ROOT)

    def test_a_direct_first_leg_and_a_solo_first_leg_carry_the_pins_too(self):
        for leg_arguments in (DIRECT, {"capability": "autopilot-code", "shape": "solo", "why": "one worker"}):
            with self.subTest(shape=leg_arguments["shape"]):
                self.tearDown()
                self.setUp()
                self.set_briefs(leg_arguments, leg_arguments)
                self.set_interview({"legs": [leg_arguments]})
                self.settle()
                self.assertEqual(self.first_leg()["selection_pins"], self.route["selection_pins"])

    def test_a_pin_the_user_never_gave_adds_no_field_to_the_leg(self):
        self.tearDown()
        self.PINS, self.OWNER_HARNESS = [], None
        self.setUp()
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        self.settle()
        self.assertNotIn("selection_pins", self.route)
        leg = self.first_leg()
        self.assertNotIn("selection_pins", leg)
        self.assertEqual({n.get("harness_affinity") for n in leg["nodes"] if n.get("dispatch_depth") == 2}, {"diverse"})

    def test_a_frame_only_pin_is_sealed_on_the_leg_without_touching_worker_affinity(self):
        self.tearDown()
        self.PINS, self.OWNER_HARNESS = ["frame=claude"], None
        self.setUp()
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        self.settle()
        leg = self.first_leg()
        self.assertEqual(leg["selection_pins"], self.route["selection_pins"])
        self.assertEqual({n["harness_affinity"] for n in leg["nodes"] if n.get("dispatch_depth") == 2}, {"diverse"})

    def test_the_owner_pin_reaches_the_first_legs_work_request_even_when_the_frames_request_did_not_name_it(self):
        self.tearDown()
        self.OWNER_HARNESS = None
        self.setUp()
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        self.settle()
        self.assertEqual(self.first_leg()["work_request"]["owner_harness"], "claude")

    def test_the_leg_gets_its_own_copy_of_the_pins_and_the_frame_route_is_not_changed(self):
        before = json.dumps(self.route["selection_pins"], sort_keys=True)
        compiled = R._leg_compose_kwargs(RP.leg_arguments(CODE_STAGED), frame_route=self.route,
                                         frame_cycle_id="cyc_" + "a" * 32, slug="x")
        pins = compiled["selection_pins"]
        self.assertEqual(pins, self.pins_sealed_on_frame())
        self.assertNotIn("contract_version", pins)
        pins["worker"]["harness"] = "codex"
        self.assertEqual(json.dumps(self.route["selection_pins"], sort_keys=True), before)

    def test_the_readiness_probe_asks_about_a_pinned_harness_even_if_the_user_policy_left_it_out(self):
        seen = []
        with patch_split(R, "_compose_default_children", return_value=("codex",)), \
                patch_split(R, "_compose_readiness",
                                  side_effect=lambda *a, **kw: seen.append((a[3], kw.get("owner_harnesses"))) or {"tuples": [], "candidates": []}):
            REAL_PROPOSAL_READINESS(self.route, self.jobs)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], ("codex",))
        with patch_split(R, "_compose_default_children", wraps=R._compose_default_children) as children, \
                patch_split(R, "_compose_readiness", return_value={"tuples": [], "candidates": []}):
            REAL_PROPOSAL_READINESS(self.route, self.jobs)
        self.assertIn(mock.call(self.pins_sealed_on_frame()), children.call_args_list)


CRASH_EXIT = 77


BOUNDARIES = ("after-intent-save", "after-decision-write", "after-compiled-snapshot", "after-route-publish",
              "after-route-bind", "run-before-row", "run-after-row", "after-first-start",
              "after-first-start-receipt", "after-complete", "after-close", "after-manifest",
              "after-finalize")


def driver(context_path, crash_at):
    """One `_framed_settle` in this process with the fixture's controls; `crash_at` kills it there."""
    context = json.loads(Path(context_path).read_text(encoding="utf-8"))
    os.environ.clear()
    os.environ.update(context["env"])
    jobs, path = Path(context["jobs"]), Path(context["route_file"])
    route = json.loads(path.read_text(encoding="utf-8"))
    W._ROUTE_MODULE = R

    def hook(name):
        if crash_at == "after-manifest" and name == "finalize-crash-after-manifest":
            return True
        if name == crash_at:
            os._exit(CRASH_EXIT)
    W.FAULT_HOOK = hook

    def in_process_cli(_jobs, *argv):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if argv[0] == "complete":
            verified = R.verify_route(raw)
            node = next(n for n in verified["nodes"] if n["id"] == argv[argv.index("--node") + 1])
            R.complete_node(verified, node, node["id"], Path(argv[argv.index("--evidence") + 1]))
        else:
            R.close_route(R.verify_route(raw, allow_stale_registry=True), path,
                          summary=argv[argv.index("--summary") + 1], allow_unproven=False)
        return ""

    def run(command, **kwargs):
        if crash_at == "run-before-row":
            os._exit(CRASH_EXIT)
        value = lambda flag: command[command.index(flag) + 1]
        leg = json.loads(Path(value("--route-evidence")).read_text(encoding="utf-8"))
        meta = {"attempt_id": value("--attempt-id"), "parent_sid": "parent", "launch_started": "1",
                "worker_type": "owner", "dispatch_depth": "1", "route_id": leg["route_id"],
                "route_hash": leg["route_hash"], "owner_route_id": leg["route_id"],
                "owner_route_hash": leg["route_hash"], "parent_completion_delivery": "codex-managed-gateway"}
        with jobs.open("a") as stream:
            stream.write("now\topen\t12\tparent\ttask\t" + ",".join(k + "=" + v for k, v in meta.items()) + "\n")
        if crash_at == "run-after-row":
            os._exit(CRASH_EXIT)
        return subprocess.CompletedProcess(command, 0, "registered=1 started=1 child_spawned=1\n", "")

    def readiness(probed_route, _jobs):
        # Fixed evidence, bound to the exact cwd probed: the prepared worktree the leg seals.
        checked = str(Path(probed_route["cwd"]).resolve())
        return {"tuples": [{**T.nested("claude", "codex"), "checked_worktree": checked}],
                "candidates": T.registered_headless()["candidates"]}

    real_prepare = R.prepare_isolated_worktree

    def prepare(cwd, slug, **kwargs):
        target, repository = str(Path(cwd).resolve()), str(R.ROOT.resolve())
        if os.path.commonpath([target, repository]) == repository:
            raise AssertionError("the driver reached the checkout running the tests: " + target)
        return real_prepare(cwd, slug, **kwargs)

    interview = json.loads(Path(context["interview"]).read_text(encoding="utf-8"))
    answers = json.loads(Path(context["answers"]).read_text(encoding="utf-8"))
    with split_patch("dispatch_contract.completion_marker_gate"), \
            mock.patch.object(W, "_route_cli", side_effect=in_process_cli), \
            mock.patch.object(R, "proposal_readiness", side_effect=readiness), \
            mock.patch.object(R, "prepare_isolated_worktree", side_effect=prepare), \
            mock.patch.object(W, "_recorded_interview", return_value=(interview, answers)), \
            mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
            mock.patch.object(W, "join_selected_attempts", return_value={"state": "timeout", "children": []}), \
            mock.patch("route_parent_close.owner_continuation_processes", side_effect=owner_observation), \
            mock.patch.object(W, "parent_next", return_value=("end-turn", "fixture", "")):
        result = W._framed_settle(route, path, jobs, {"route_id": route["route_id"]}, run=run)
    print("RESULT " + json.dumps(result, sort_keys=True))
    return 0


class InterruptionTest(OwnCheckout, StartBase):
    """A164-6: stop at each boundary of the transaction, run the same start again in a fresh process,
    and read the registry, route files, record and manifest back from disk. The fresh process
    prepares the source leg's worktree for real, in the frame's own checkout."""

    def setUp(self):
        super().setUp()
        self.set_briefs(CODE_STAGED, CODE_STAGED)
        self.set_interview({"legs": [CODE_STAGED]})
        base = Path(self._tmp.name)
        (base / "interview.json").write_text(json.dumps(self.interview), encoding="utf-8")
        (base / "answers.json").write_text(json.dumps(self.answers), encoding="utf-8")
        self.context = base / "context.json"
        self.context.write_text(json.dumps({
            "env": dict(os.environ), "jobs": str(self.jobs), "route_file": str(self.path),
            "interview": str(base / "interview.json"), "answers": str(base / "answers.json")}), encoding="utf-8")

    def run_driver(self, crash_at=""):
        return subprocess.run([sys.executable, str(Path(__file__).resolve()), "--driver", str(self.context), crash_at],
                              text=True, capture_output=True, env=dict(os.environ))

    def result_of(self, done):
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        return json.loads(done.stdout.split("RESULT ", 1)[1])

    def assert_settled_once(self, result):
        self.assertEqual((result["state"], result["owner_started"]), ("running", True), result)
        self.assertEqual((len(self.leg_routes()), len(self.registry_rows())), (1, 1))
        record = self.record()
        self.assertEqual(record["first_leg"]["route"]["route_id"], self.leg_routes()[0].stem)
        self.assertEqual(record["first_leg"]["start_receipt"]["owner_attempt_id"], result["owner_attempt_id"])
        self.assertEqual(record["digest"], RP.decision_digest(record["decision"]))
        self.assertTrue(R.outcome_path(self.path).exists())
        outcome = json.loads(R.outcome_path(self.path).read_text(encoding="utf-8"))
        self.assertIs(outcome["terminal_gate_proven"], True)
        cycle = record["decision"]["frame_route"]["cycle_id"]
        self.assertEqual(P.read_cycle_record(self.root, cycle)["state"], "sealed")
        directory = self.jobs.parent / "completion" / self.route["route_id"]
        self.assertEqual([p.name for p in sorted(directory.glob("route-decision.[0-9]*.json"))],
                         ["route-decision.1.json"])             # the one marker of the terminal, never a second
        # One allocation from origin's tip, sealed with evidence probed there; the primary is untouched.
        leg = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
        self.assertEqual(leg["cwd"], str((self.primary.parent / "repo-wt" / self.route["slug"]).resolve()))
        self.assertEqual({row["checked_worktree"] for row in leg["dispatch_evidence"]["tuples"]}, {leg["cwd"]})
        self.assertEqual(fixture_git(leg["cwd"], "rev-parse", "HEAD"), self.remote_sha)
        records = [json.loads(p.read_text(encoding="utf-8"))
                   for p in (self.root / ".runtime" / "worktree-preparation").glob("*.json")]
        self.assertEqual([(r["state"], str(Path(r["path"]).resolve())) for r in records], [("ready", leg["cwd"])])
        self.assertEqual((fixture_git(self.primary, "rev-parse", "HEAD"),
                          fixture_git(self.primary, "status", "--porcelain")), (self.primary_head, ""))

    def test_an_uninterrupted_run_in_a_fresh_process_settles_once_and_a_repeat_changes_nothing(self):
        first = self.result_of(self.run_driver())
        self.assert_settled_once(first)
        before = (self.record_path().read_bytes(), self.registry_rows(), [p.name for p in self.leg_routes()])
        second = self.result_of(self.run_driver())
        self.assertEqual({k: v for k, v in second.items() if k != "route_decision"},
                         {k: v for k, v in first.items() if k != "route_decision"})
        self.assertEqual((self.record_path().read_bytes(), self.registry_rows(), [p.name for p in self.leg_routes()]), before)

    def test_selected_same_graph_brief_survives_crash_and_resume(self):
        for boundary in ("after-intent-save", "after-decision-write", "after-route-publish", "after-first-start"):
            with self.subTest(boundary=boundary):
                self.tearDown()
                self.setUp()
                self.set_briefs({**CODE_STAGED, "verify": "first check"},
                                {**CODE_STAGED, "verify": "chosen check", "done_when": ["chosen result"]})
                def readiness(route, jobs):
                    return {"tuples": [{**T.nested("claude", "codex"), "checked_worktree": str(Path(route["cwd"]).resolve())}],
                            "candidates": T.registered_headless()["candidates"]}
                with mock.patch.object(R, "proposal_readiness", side_effect=readiness):
                    rows = W._proposal_rows(self.route, self.jobs, *W._framed_cycle(self.route))
                questions = W._interview_questions(rows)
                for number, item in enumerate(questions):
                    item.update(topic=f"topic {number}", question=f"Question {number}?", why="Choose.")
                    for at, option in enumerate(item["options"]):
                        option.update(label=f"Option {at}", means=f"Option {at}")
                interview = {"schema": FI.SCHEMA, "route_id": self.route["route_id"], "round": 1,
                             "summary": "-", "understanding": "Do the requested work.",
                             "brief": {"problem": "p", "outcome": "o", "affected": "a", "constraints": "c", "open": ""},
                             "questions": questions}
                with mock.patch.object(R, "proposal_readiness", side_effect=readiness):
                    interview, errors = W._marked_route_proposals(self.route, self.jobs, interview)
                self.assertEqual(errors, [])
                self.assertIn("route_proposals", interview, (questions, rows))
                answers = {"schema": FI.ANSWERS_SCHEMA, "route_id": self.route["route_id"], "round": 1,
                           "actor_kind": "user", "understanding_confirmed": True, "correction": "",
                           "answers": {FI.ROUTE_QUESTION_ID: {"choice": 1, "note": ""}}}
                base = Path(self._tmp.name)
                (base / "interview.json").write_text(json.dumps(interview), encoding="utf-8")
                (base / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
                self.assertEqual(self.run_driver(boundary).returncode, CRASH_EXIT)
                result = self.result_of(self.run_driver())
                self.assertEqual(result.get("state"), "running", (result, self.record()["decision"]))
                self.assert_settled_once(result)
                record = self.record()
                self.assertEqual(record["decision"]["proposal"]["legs"][0]["verify"], "chosen check")
                route = json.loads(self.leg_routes()[0].read_text(encoding="utf-8"))
                self.assertTrue(RP.leg_plan(route)["adopted_brief"].endswith("frame-alternative/direction-brief.md"))

    def test_a164_6_every_boundary_resumes_to_one_record_one_route_and_one_attempt(self):
        for boundary in BOUNDARIES:
            with self.subTest(boundary):
                self.tearDown()
                self.setUp()
                crashed = self.run_driver(boundary)
                self.assertNotEqual(crashed.returncode, 0, (boundary, crashed.stdout[-500:]))
                if boundary != "after-manifest":
                    self.assertEqual(crashed.returncode, CRASH_EXIT, (boundary, crashed.stderr[-2000:]))
                saved = self.record_path().read_bytes() if self.record_path().exists() else None
                rows_then = len(self.registry_rows())
                self.assertLessEqual(rows_then, 1)
                result = self.result_of(self.run_driver())
                self.assert_settled_once(result)
                if saved is not None:
                    self.assertEqual(json.loads(saved)["decision"], self.record()["decision"])
                    self.assertEqual(json.loads(saved)["digest"], self.record()["digest"])
                again = self.result_of(self.run_driver())
                self.assertEqual({k: v for k, v in again.items() if k != "route_decision"},
                                 {k: v for k, v in result.items() if k != "route_decision"})
                self.assertEqual((len(self.leg_routes()), len(self.registry_rows())), (1, 1))

    def test_the_decision_is_written_before_anything_else_and_a_crash_before_it_writes_none(self):
        crashed = self.run_driver("after-intent-save")
        self.assertEqual(crashed.returncode, CRASH_EXIT)
        self.assertFalse(self.record_path().exists())
        self.assertEqual((self.leg_routes(), self.registry_rows()), ([], []))
        crashed = self.run_driver("after-decision-write")
        self.assertEqual(crashed.returncode, CRASH_EXIT)
        record = self.record()
        self.assertNotIn("first_leg", record)
        self.assertEqual((self.leg_routes(), self.registry_rows()), ([], []))
        self.assertFalse(R.outcome_path(self.path).exists())

    def test_a_crash_between_publishing_the_route_and_binding_its_id_does_not_make_a_second_route(self):
        self.assertEqual(self.run_driver("after-route-publish").returncode, CRASH_EXIT)
        self.assertEqual(len(self.leg_routes()), 1)
        self.assertNotIn("route", self.record()["first_leg"])
        published = self.leg_routes()[0].read_bytes()
        self.assert_settled_once(self.result_of(self.run_driver()))
        self.assertEqual(self.leg_routes()[0].read_bytes(), published)           # never rewritten or recompiled

    def test_a_crash_after_the_row_was_written_but_before_the_receipt_reuses_that_attempt(self):
        self.assertEqual(self.run_driver("run-after-row").returncode, CRASH_EXIT)
        self.assertEqual(len(self.registry_rows()), 1)
        self.assertNotIn("start_receipt", self.record()["first_leg"])
        before = self.registry_rows()
        self.assert_settled_once(self.result_of(self.run_driver()))
        self.assertEqual(self.registry_rows(), before)


# These subclasses reuse the parent's fixture for their own tests and override none of its
# setUp, tearDown, class attributes or helpers: the inherited tests would only run again.
for _klass, _parent in (
    (BlockedProgressTest, LegPlanTest),
):
    for _name in dir(_parent):
        if _name.startswith("test") and callable(getattr(_parent, _name)) and _name not in _klass.__dict__:
            setattr(_klass, _name, None)
del _klass, _parent, _name  # a module-level class alias would be collected again


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--driver":
        raise SystemExit(driver(sys.argv[2], sys.argv[3]))
    unittest.main()
