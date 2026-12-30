#!/usr/bin/env python3
"""A unit route launched and finished (design 2b): the leg's start, its sealed tuple, its end.

Real compose, real route files and real unit heads. The model launch is the one injected piece (the
fake `run` below stands where `dispatch-owner.py` would start the worker); the three-harness run with a
fake model is `harness_behavior_cases_unit_route.py`.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import subprocess
import tempfile
from threading import Event
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


F = _load("framed_route_for_unit_launch", "framed_route.test.py")
T, R, L = F.T, F.R, F.L
import dispatch_contract as DC  # noqa: E402
import dispatch_completion_join as JOIN  # noqa: E402
import dispatch_replacement as REPLACEMENT  # noqa: E402
import dispatch_terminal_commit as DTC  # noqa: E402
import codex_dispatch_terminal as TERMINAL  # noqa: E402
import owner_route_binding as BINDING  # noqa: E402
import unit_continue as UC  # noqa: E402
import work_intent  # noqa: E402
import work_start as W  # noqa: E402
from capability_route_nodes import staged_unit_profile  # noqa: E402
from dispatch_contract_policy import headless_attempt_policy  # noqa: E402
from route_plan import is_depth0_leg  # noqa: E402

BRIEF = "Review PR #1 and say what blocks it.\n"


def sent_followups(receipt, jobs):
    """Every wording a matcher that goes by the text accepts, the current one first (`COMPLETION_MATCH_VARIANTS`)."""
    import notice_text
    return JOIN.with_sent_wordings(JOIN.completion_followup_text(receipt, jobs=str(jobs), lang=lang, **options)
                                   for lang in notice_text.languages() for options in JOIN.COMPLETION_MATCH_VARIANTS)


class UnitLegBase(F.FramedBase):
    def unit_route(self, unit="qa/code-review", **overrides):
        arguments = dict(capability=None, capability_mode=None, shape=None, graph=None, slug="unit-launch",
                         cwd=R.ROOT, artifact_root=self.root, spec_read="fixture", campaign_key="unit-key",
                         unit=unit, registered_headless_evidence=T.registered_headless(),
                         work_request={"text": BRIEF, "owner_harness": None})
        arguments.update(overrides)
        route = R.compose_route(**arguments)
        return route, Path(L.admit_runtime_route(self.root, route).route_file)

    @staticmethod
    def leg_row(route, path, status="open", **extra):
        node = route["nodes"][0]
        fields = {"attempt_id": W.attempt_id(route, "unit"), "route_id": route["route_id"],
                  "route_hash": route["route_hash"], "route_node": "unit", "route_file": str(path),
                  "worker_type": node["worker_type"], "unit": node["unit"], "dispatch_depth": "1",
                  "registered_worker": "1", "attempt_schema_version": "2", "transport": "headless",
                  "execution_surface": "registered-headless", "harness": "claude", "capability": "unit",
                  "workflow_completion": "runtime-v1", "parent_completion_delivery": "claude-parent-runtime",
                  "parent_sid": "parent", **extra}
        meta = ",".join(f"{key}={value}" for key, value in fields.items())
        return f"2026-11-17T00:00:00Z\t{status}\t/w\t/w\tunit-launch-unit\t{meta}\n"


class StagedGradeTest(unittest.TestCase):
    def test_a_unit_gets_the_grade_its_staged_recipes_declare(self):
        registry = R.TOPO.load_registry()
        for unit, grade in (("qa/code-review", "light"), ("qa/security-review", "balanced-deep"),
                            ("research/plan-review", "balanced-deep"), ("qa/test", "light"),
                            ("qa/assumption-check", "light")):   # the last is only a parallel-group check leg
            with self.subTest(unit=unit):
                self.assertEqual(staged_unit_profile(registry, unit), grade)
        self.assertEqual(staged_unit_profile(registry, "qa/not-in-any-recipe"), "light")   # the staged default


class UnitGradeTest(UnitLegBase):
    def test_the_sealed_grade_is_the_staged_one_and_a_given_profile_wins(self):
        self.assertEqual(self.unit_route("qa/code-review")[0]["nodes"][0]["model_profile"], "light")
        self.assertEqual(self.unit_route("qa/security-review", slug="unit-sec")[0]["nodes"][0]["model_profile"],
                         "balanced-deep")
        given = self.unit_route("qa/code-review", slug="unit-given", profile="deep")[0]
        self.assertEqual(given["nodes"][0]["model_profile"], "deep")


class UnitCardTest(UnitLegBase):
    def test_the_card_counts_one_worker_and_no_owner_and_offers_no_other_intensity(self):
        route, _ = self.unit_route()
        lines = "\n".join(R.compose_decision_lines(route))
        self.assertIn("worker_dispatches=1 owner_dispatches=0", lines)
        self.assertNotIn("--intensity strong", lines)


class UnitStartTest(UnitLegBase):
    def setUp(self):
        super().setUp()
        self.route, self.path = self.unit_route()
        self.jobs = Path(self.root) / "jobs.log"
        self.jobs.write_text("")
        self.commands = []
        for patch in (mock.patch.object(W, "default_parent_session_id", return_value="parent"),
                      mock.patch.object(W, "prepare_task_request", return_value=None)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_launch(self, command, **kwargs):
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 65, "check=failed\nreason=fixture\nchild_spawned=0\n", "")

    def test_the_leg_starts_with_the_brief_and_its_own_node_and_no_owner(self):
        result = W.start_work(self.route, self.path, self.jobs, run=self.run_launch)
        command, = self.commands
        self.assertEqual(command[command.index("--route-node") + 1], "unit")
        self.assertEqual(command[command.index("--prompt-text") + 1], BRIEF)      # nothing is added to the brief
        self.assertNotIn("--prompt-file", command)
        self.assertEqual(command[command.index("--attempt-id") + 1], W.attempt_id(self.route, "unit"))
        # A refused launch names itself and the way on; it is not the owner path's `quick-owner-node-missing`.
        self.assertEqual((result["state"], result["reason"]), ("needs-attention", "unit-launch-not-admitted"))
        self.assertNotIn("owner-launch-not-admitted", json.dumps(result))
        self.assertFalse(result["owner_started"])

    def test_a_registered_leg_is_followed_and_never_launched_again(self):
        self.jobs.write_text(self.leg_row(self.route, self.path))
        pending = {"state": "pending", "children": []}
        with mock.patch.object(W, "join_selected_attempts", return_value=pending):
            result = W.start_work(self.route, self.path, self.jobs, run=self.run_launch)
        self.assertEqual(self.commands, [])
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["unit_attempt_id"], W.attempt_id(self.route, "unit"))
        self.assertIn("parent_next", result)

    def test_start_reuses_the_registry_index_and_observes_launch_and_join_writes(self):
        earlier = "2026-11-17T00:00:00Z\tdone\t/w\t/w\told\tattempt_id=att-old\n"
        self.jobs.write_text(earlier)
        registry_reads = []
        read_text = Path.read_text

        def read(path, *args, **kwargs):
            if path == self.jobs:
                registry_reads.append(path)
            return read_text(path, *args, **kwargs)

        def launch(command, **kwargs):
            self.commands.append(command)
            self.jobs.write_text(earlier + self.leg_row(self.route, self.path))
            return subprocess.CompletedProcess(command, 0, "check=ok\nchild_spawned=1\n", "")

        def join(**kwargs):
            new = self.jobs.with_suffix(".new")
            new.write_text(earlier + self.leg_row(
                self.route, self.path, parent_completion_delivery="codex-parent-runtime"))
            new.replace(self.jobs)
            return {"state": "pending", "children": []}

        with mock.patch.object(Path, "read_text", read), \
             mock.patch.object(W, "join_selected_attempts", side_effect=join), \
             mock.patch.object(W, "parent_next", return_value=("end-turn", "fixture", "")) as parent_next:
            result = W.start_work(self.route, self.path, self.jobs, run=launch)
        command, = self.commands
        attempt = W.attempt_id(self.route, "unit")
        self.assertEqual(command[command.index("--attempt-id") + 1], attempt)
        self.assertEqual((result["state"], result["unit_attempt_id"]), ("running", attempt))
        self.assertEqual(parent_next.call_args.args, ("codex-parent-runtime", attempt))
        self.assertLessEqual(len(registry_reads), 1)

    def test_registry_index_preserves_duplicate_and_legacy_rows(self):
        first = self.leg_row(self.route, self.path)
        later = self.leg_row(self.route, self.path, status="done", note="fixture")
        attempt = W.attempt_id(self.route, "unit")
        for sep in ("\n", "\r\n", "\u2028"):
            with self.subTest(separator=sep):
                self.jobs.write_text(sep.join((first.rstrip(), later.rstrip(), "")))
                status, metadata = W._rows(self.jobs)[attempt]
                self.assertEqual((status, metadata["note"]), ("done", "fixture"))

    def test_a_finished_leg_reports_its_outcome(self):
        self.jobs.write_text(self.leg_row(self.route, self.path, status="done"))
        outcome = {"attempt_id": W.attempt_id(self.route, "unit"), "classification": "success"}
        with mock.patch.object(W, "join_selected_attempts", return_value={"state": "ready", "children": []}), \
                mock.patch.object(W, "_outcome", return_value=outcome):
            result = W.start_work(self.route, self.path, self.jobs, run=self.run_launch)
        self.assertEqual((result["state"], result["result"]), ("completed", outcome))
        self.assertEqual(self.commands, [])


    def test_cancelled_unit_receipts_offer_inspection_and_no_restart(self):
        import route_parent_close
        from start_receipt import next_line

        cancelled = JOIN.CurrentDeliveryState(
            None, "", "", "", "done", "CANCELLED", True, 0, False,
            cancelled=True, cancellation_requested=True)
        stopped = JOIN.CurrentDeliveryState(None, "", "", "", "done", "", True, 0, False)
        for end, state, row_metadata in (
            ("parent cancellation", cancelled, {"note": "cancelled-by-parent"}),
            ("Fleet stop", stopped, {"note": route_parent_close.STOP_NOTE, **route_parent_close.STOP_EVIDENCE}),
        ):
            with self.subTest(end=end):
                self.jobs.write_text(self.leg_row(self.route, self.path, status="done",
                                                  launch_started="1", **row_metadata))
                with mock.patch.object(W, "join_selected_attempts", return_value={"state": "ready"}), \
                        mock.patch.object(W, "current_delivery_state", return_value=state):
                    receipt = W.start_work(self.route, self.path, self.jobs, run=self.run_launch)
                self.assertEqual(receipt["state"], "cancelled", receipt)
                self.assertEqual(receipt["result"].get("cancellation_requested", False), state.cancellation_requested)
                self.assertEqual(receipt["result"].get("stopped", False), not state.cancellation_requested)
                self.assertEqual(receipt["result"]["required_action"], "")
                self.assertEqual(receipt["result"]["recovery_command"], "")
                self.assertEqual(receipt["resume_command"], "")
                self.assertEqual((receipt["parent_next"], receipt["parent_next_command"]), ("inspect-receipt", ""))
                self.assertIn("Inspect the unit cancellation receipt.", next_line(receipt))
                self.assertNotIn("start --route", next_line(receipt))
                self.assertEqual(self.commands, [])


class UnitVerificationStartTest(UnitLegBase):
    def test_review_unit_uses_review_pin_at_launch_selection(self):
        import route_authority as authority
        pins = {"worker": {"harness": "claude", "model": None, "effort": None},
                "review": {"harness": "codex", "model": None, "effort": None}}
        route, _ = self.unit_route(selection_pins=pins)
        node = route["nodes"][0]
        self.assertEqual(node["worker_type"], "review")
        self.assertEqual(authority.pinned_launch_harness(route, worker_type=node["worker_type"],
                                                       requested="claude", available=lambda _: True),
                         ("codex", "claude"))

    def test_verification_units_keep_the_loopback_projection_when_general_network_is_off(self):
        from codex_permission_profile import code_stage_profile_config
        from dispatch_contract_base import codex_worker_network_posture

        for unit in ("qa/test", "qa/code-review", "qa/security-review"):
            with self.subTest(unit=unit):
                route, path = self.unit_route(unit, slug=unit.replace("/", "-"), field="code")
                jobs = Path(self.root) / "jobs.log"
                jobs.write_text("")

                def launch(command, **kwargs):
                    sealed = json.loads(path.read_text())
                    node = sealed["nodes"][0]
                    network = codex_worker_network_posture(
                        dispatch_depth=node["dispatch_depth"], worker_type=node["worker_type"],
                        sandbox="workspace-write")
                    self.assertTrue(network)
                    with mock.patch("verification_runtime.sys.platform", "linux"), \
                         mock.patch("codex_permission_profile.local_verification_available", return_value=True):
                        _, status = code_stage_profile_config(
                            sealed["cwd"], [str(self.root)], "workspace-write", network,
                            route=sealed, node_id=node["id"])
                        self.assertEqual(status, "not-applicable")
                        profile, status = code_stage_profile_config(
                            sealed["cwd"], [str(self.root)], "workspace-write", False,
                            route=sealed, node_id=node["id"])
                    if unit == "qa/security-review":
                        self.assertEqual(status, "not-applicable")
                    else:
                        self.assertEqual(status, "applied")
                        body = profile["permissions"][profile["default_permissions"]]
                        self.assertTrue(body["network"]["allow_local_binding"])
                        self.assertEqual(body["network"]["domains"], {})
                        self.assertFalse(body["network"]["dangerously_allow_all_unix_sockets"])
                    return subprocess.CompletedProcess(command, 65, "check=failed\nreason=fixture\n", "")

                with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                     mock.patch.object(W, "prepare_task_request", return_value=None):
                    W.start_work(route, path, jobs, run=launch)


class UnitAgainTest(UnitLegBase):
    def test_the_compose_again_command_of_an_autoclosed_unit_route_names_its_unit(self):
        route, _ = self.unit_route()
        argv = __import__("shlex").split(W._compose_again(route))
        self.assertEqual(argv[argv.index("--unit") + 1], "qa/code-review")
        self.assertNotIn("--capability", argv)
        # ... and the command it gives is one compose accepts (`--explain` writes nothing and starts nothing).
        explain = argv[:argv.index("--start")] + argv[argv.index("--start") + 1:] + ["--explain"]
        done = subprocess.run(explain, text=True, capture_output=True, check=False, cwd=str(R.ROOT),
                              env={**F.clean_environment(), "AGENT_HOME": str(R.ROOT)})
        self.assertNotIn("compose-unit-conflict", done.stderr)
        self.assertNotIn("compose-capability-unknown", done.stderr)


class UnitFailedLegTest(UnitLegBase):
    def test_a_leg_that_did_not_pass_says_what_to_run_instead_of_repeating_the_start(self):
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text(UnitLegBase.leg_row(route, path, status="done"))
        outcome = {"attempt_id": W.attempt_id(route, "unit"), "classification": "failure"}
        with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                mock.patch.object(W, "join_selected_attempts", return_value={"state": "ready", "children": []}), \
                mock.patch.object(W, "_outcome", return_value=outcome):
            result = W.start_work(route, path, jobs, run=lambda *a, **k: self.fail("a finished leg is never launched"))
        self.assertEqual((result["state"], result["required_action"]), ("needs-attention", "compose-again"))
        self.assertIn("--unit qa/code-review", result["parent_next_command"])
        self.assertNotIn("start --route", result["parent_next_command"])


    def test_silent_unit_exit_has_no_automatic_replacement_and_can_compose_again(self):
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        original = self.leg_row(route, path, status="done", note="dead-worker-silent-exit",
                                launch_started="1", failure_class="protocol", artifact_root=route["artifact_root"])
        jobs.write_text(original)
        aid = W.attempt_id(route, "unit")

        def unexpected_launch(*args, **kwargs):
            self.fail("a resultless unit must not start an automatic replacement")

        self.assertIsNone(REPLACEMENT.accept_terminal_delivery_duty(jobs, aid))
        self.assertEqual(REPLACEMENT.advance_batch(jobs, {aid}, run=unexpected_launch), ({aid}, [], []))
        with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                mock.patch.object(W, "join_selected_attempts", return_value={"state": "ready"}):
            receipt = W.start_work(route, path, jobs, run=unexpected_launch)
        self.assertEqual((receipt["state"], receipt["required_action"]), ("needs-attention", "compose-again"))
        self.assertIn("--unit qa/code-review", receipt["parent_next_command"])
        self.assertEqual(jobs.read_text(), original)
        self.assertIsNone(REPLACEMENT.source_reservation(jobs, aid))


class UnitInterruptedCorrectionTest(UnitLegBase):
    correction = "The missing information is in the second input."
    target_harness = "codex"

    def setUp(self):
        super().setUp()
        import artifact_producer as producer
        self.producer = producer
        self.route, self.path = self.unit_route("general/explore")
        self.aid = W.attempt_id(self.route, "unit")
        self.artifacts = producer.prepare_route_artifact_env(self.path, start=True, jobs=self.jobs)
        self.report = Path(self.artifacts["AGENT_ARTIFACT_OUTPUT_DIR"]) / "units/unit/report.md"
        self.report.parent.mkdir(parents=True, exist_ok=True)
        self.report.write_text("Partial findings from the original worker\n")
        self.log = Path(self.root) / "unit.jsonl"
        self.commands = []
        self.source = dict(attempt_id=self.aid, jobs_path=self.jobs, worktree=self.route["cwd"],
                           route_id=self.route["route_id"], route_node="unit", launch_lifecycle="detached",
                           replacement_input_argv=["--start", "--prompt-text", BRIEF])
        self.enterContext(mock.patch.object(W, "default_parent_session_id", return_value="parent"))
        self.enterContext(mock.patch.object(W, "join_selected_attempts", side_effect=self.join))
        self.enterContext(mock.patch.object(W, "_outcome", return_value={"classification": "failure"}))
        self.enterContext(mock.patch("route_parent_close.owner_continuation_processes",
                                     return_value=(DC.ProcessQuiescence("quiescent", "fixture-drained"), [])))
        self.enterContext(mock.patch.object(REPLACEMENT, "_capacity_hold", return_value=None))
        self.enterContext(mock.patch.object(REPLACEMENT, "_settle_terminal_cleanup"))

    def join(self, *, expected_attempts, **kwargs):
        status = next(W._rows(self.jobs)[attempt][0] for attempt in expected_attempts)
        return {"state": "ready" if status == "done" else "pending", "children": []}

    @staticmethod
    def leg_row(route, path, status="open", **extra):
        raw = UnitLegBase.leg_row(route, path, status, **{"fallback_hop": "same-harness-headless", **extra})
        fields = raw.split("\t")
        fields[2:4] = [route["cwd"], route["cwd"]]
        return "\t".join(fields)

    def interrupted(self, *, blocked=False, harness="codex", **extra):
        messages = []
        disposition = {"note": "dead-missing-result", "failure_class": "contract"}
        if blocked:
            disposition = {"note": "dead-worker-blocked", "failure_class": "blocked",
                           "classifier_source": "completion-join-terminal-verdict-v1",
                           "reconcile_reason": "typed-blocked", "terminal_event": "turn.completed"}
            messages = [{"type": "item.completed", "item": {"type": "agent_message", "text":
                         f"artifact: {self.report}\nverdict: BLOCKED\nblocker: Fixture answer needed"}},
                        {"type": "turn.completed"}]
        self.log.write_text("".join(json.dumps(message) + "\n" for message in messages))
        sealed = REPLACEMENT.seal_launch_input(SimpleNamespace(**self.source), harness, BRIEF)
        metadata = {**DC.parse_registry_metadata(sealed), **disposition, "attempt_id": self.aid, "harness": harness,
                    "launch_started": "1", "launch_outcome": "spawned", "parent_harness": "codex",
                    "log_file": str(self.log), "artifact_root": self.route["artifact_root"], **extra}
        self.jobs.write_text(self.leg_row(self.route, self.path, status="done", **metadata))
        if blocked:
            fields, row = REPLACEMENT.registry_rows(self.jobs)[self.aid]
            terminal = REPLACEMENT.terminal_observation(fields, row)
            self.assertEqual((terminal["state"], terminal["verdict"]), ("valid", "BLOCKED"), terminal["reason"])
        return metadata

    def launch(self, command, *, start=True, **kwargs):
        self.commands.append(command)
        def option(flag):
            return REPLACEMENT._argv_value(command, flag)
        self.assertEqual(Path(option("--route-evidence")), self.path)
        self.assertEqual(option("--route-node"), "unit")
        prior = option("--automatic-retry-of")
        status, predecessor = W._rows(self.jobs)[prior]
        self.assertEqual((status, predecessor["route_id"]), ("done", self.route["route_id"]))
        self.assertEqual(option("--continues-attempt-id"), prior)
        turn = str(UC.turn_of(predecessor))
        self.assertEqual(option("--turn"), turn)
        self.assertEqual(Path(option("--prompt-file")).read_text(), BRIEF)
        env = self.producer.prepare_route_artifact_env(self.path, start=True, jobs=self.jobs)
        self.assertEqual(env["AGENT_ARTIFACT_CYCLE_ID"], self.artifacts["AGENT_ARTIFACT_CYCLE_ID"])
        aid = option("--attempt-id")
        options = [f"{flag}={option(flag)}" for flag in ("--continues-attempt-id", "--turn", "--continuation-text")]
        candidate = {**self.source, "attempt_id": aid, "replacement_input_argv": options}
        sealed = REPLACEMENT.seal_launch_input(SimpleNamespace(**candidate), self.target_harness, BRIEF)
        session = UC.session_plan(self.jobs, prior, self.target_harness)
        row = self.leg_row(self.route, self.path, status="open", attempt_id=aid, harness=self.target_harness,
                           automatic_retry_of=prior, continues_attempt_id=prior, turn=turn,
                           parent_harness="codex", artifact_root=self.route["artifact_root"],
                           session=session.row_value, **DC.parse_registry_metadata(sealed))
        if DC.claim_attempt_row(self.jobs, aid, row, launch=start) and start:
            # No subprocess is started. Only the fixture launcher records that it crossed the fence.
            with REPLACEMENT._locked(self.jobs) as lines:
                DC._atomic_registry_replace(self.jobs, [line + ",launch_started=1"
                    if DC.row_has_attempt(line.split("\t")[5], aid) else line for line in lines])
        return subprocess.CompletedProcess(command, 0, "check=ok\nchild_spawned=1\n", "")

    def assert_continued(self, source):
        code, result = self.correct()
        self.assertEqual((code, result["state"], result.get("retained")), (0, "running", False),
                         {key: result.get(key) for key in ("reason", "detail", "replacement_attention")})
        command, = self.commands
        self.assertEqual(REPLACEMENT._argv_value(command, "--continuation-text"), self.correction)
        self.assertEqual((result["turn"], result["continues_attempt_id"]), (1, self.aid))
        self.assertEqual(len(W._rows(self.jobs)), 2)
        self.assertEqual(W._rows(self.jobs)[self.aid][1]["failure_class"], source["failure_class"])
        self.assertEqual(self.report.read_text(), "Partial findings from the original worker\n")
        return result

    def correct(self, *, run=None):
        return W.correct_unit_route(self.route, self.path, self.jobs, self.correction, run=run or self.launch)

    def test_a_typed_blocked_turn_continues_in_its_open_cycle(self):
        self.interrupted(blocked=True)
        before = W.start_work(self.route, self.path, self.jobs, run=self.launch)
        self.assertEqual((before["state"], before["required_action"], self.commands),
                         ("needs-attention", "compose-again", []))
        first = self.assert_continued(W._rows(self.jobs)[self.aid][1])
        _, again = self.correct()
        self.assertEqual((again["duplicate"], again["retained"], again["unit_attempt_id"]),
                         (True, False, first["unit_attempt_id"]))
        self.assertEqual(len(self.commands), 1)

    def test_a_resultless_turn_continues_in_its_open_cycle(self):
        self.assert_continued(self.interrupted())

    def outage(self, attempt=None):
        """The unit end of 2026-12-25 (att-decc58fa...): an API that could not be reached, closed as a bad envelope."""
        disposition = {"note": "dead-invalid-envelope", "failure_class": "invalid-envelope",
                       "classifier_source": "completion-join-invalid-envelope-v1",
                       "reconcile_reason": "terminal-invalid:claude-result-runtime-error"}
        if attempt is None:
            self.target_harness = "claude"
            source = self.interrupted(harness="claude", **disposition)
        else:
            self.assertTrue(DC.close_attempt_row(self.jobs, attempt, disposition.pop("note"), evidence=disposition))
            with REPLACEMENT._locked(self.jobs) as lines:
                DC._atomic_registry_replace(self.jobs, [line + f",log_file={self.log}"
                    if DC.row_has_attempt(line.split("\t")[5], attempt) else line for line in lines])
            source = W._rows(self.jobs)[attempt][1]
        self.log.write_text(json.dumps({
            "type": "result", "subtype": "success", "is_error": True, "api_error_status": None,
            "api_error": "connection_failed",
            "result": "API Error: Can't reach the API server \u2014 check your internet or DNS (EAI_AGAIN)"}) + "\n")
        return source

    def test_a_turn_that_never_reached_the_api_continues_on_the_next_start(self):
        source = self.outage()
        # No carrier replaces a unit by itself; its notice names the cause and the way on.
        self.assertIsNone(REPLACEMENT.accept_terminal_delivery_duty(self.jobs, self.aid))
        self.assertEqual(REPLACEMENT.advance_batch(self.jobs, {self.aid}, run=self.launch), ({self.aid}, [], []))
        self.assertEqual(self.commands, [])
        receipt = {"children": [{"attempt_id": self.aid, "required_action": "inspect-done-failure"}]}
        notice = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
        line = (f"Cause for {self.aid}: network \u2014 its API server could not be reached (EAI_AGAIN). "
                "`start` on the route continues this unit.")
        self.assertEqual(notice.splitlines()[0], line)
        # A receipt that carries why no replacement started says so beside the cause; still waiting says nothing.
        for reason, shown in (("replacement-producer-not-open",
                               " Its replacement did not start: replacement-producer-not-open."),
                              (REPLACEMENT.NETWORK_WAIT, "")):
            body = JOIN.completion_followup_text({**receipt, "replacement_attention": [
                {"source_attempt_id": self.aid, "reason": reason}]}, jobs=str(self.jobs))
            self.assertEqual(body.splitlines()[0], line + shown)
        # `start` is what continues it, so the closing sentence says only that nothing started by itself.
        closing = "This notice started nothing by itself, and no manual workflow/cycle finalization is implied."
        self.assertTrue(notice.endswith(closing), notice)
        self.assertNotIn("No replacement launch", notice)
        # The body delivered before this line existed stays an exact match.
        before = notice.removeprefix(line + "\n").replace(
            closing, "No replacement launch or manual workflow/cycle finalization is implied.")
        self.assertIn(before, sent_followups(receipt, self.jobs))

        first = W.start_work(self.route, self.path, self.jobs, run=self.launch)
        self.assertEqual((first["state"], len(self.commands)), ("running", 1), first)
        self.assertIn("after a network outage", REPLACEMENT._argv_value(self.commands[0], "--continuation-text"))
        self.assertEqual(W._rows(self.jobs)[self.aid][1]["note"], source["note"])
        self.assertEqual(self.report.read_text(), "Partial findings from the original worker\n")
        # A second outage is again continued by the next explicit start.
        self.outage(first["unit_attempt_id"])
        second = W.start_work(self.route, self.path, self.jobs, run=self.launch)
        self.assertEqual((second["state"], len(self.commands)), ("running", 2), second)

    def test_a_correction_still_continues_a_turn_that_never_reached_the_api(self):
        self.assert_continued(self.outage())

    def test_a_fresh_harness_receives_the_brief_correction_and_existing_report_context(self):
        self.target_harness = "claude"
        self.correction = "---\nUse the second input."
        result = self.assert_continued(self.interrupted(blocked=True))
        self.assertEqual(result["session"], "fresh:harness-changed")
        plan = UC.session_plan(self.jobs, self.aid, self.target_harness)
        args = SimpleNamespace(automatic_retry_of=self.aid, continues_attempt_id=self.aid,
                               turn=1, continuation_text=self.correction)
        prompt = UC.turn_prompt(args, plan, "", BRIEF, self.jobs)
        self.assertIn(BRIEF.strip(), prompt)
        self.assertIn(self.correction, prompt)
        self.assertIn("If that file already exists, continue from what is there.", prompt)
        self.assertNotIn("usage limit", prompt)

    def run_correction(self, text):
        self.correction = text
        code, result = self.correct()
        self.assertEqual((code, result["state"], result["retained"]), (0, "running", False), result)
        return result["unit_attempt_id"]

    def replacement_prompt(self, plan=None):
        command = self.commands[-1]
        prior = REPLACEMENT._argv_value(command, "--automatic-retry-of")
        if plan is None:
            plan = UC.session_plan(self.jobs, prior, self.target_harness)
        args = SimpleNamespace(automatic_retry_of=prior, continues_attempt_id=prior,
                               turn=REPLACEMENT._argv_value(command, "--turn"),
                               continuation_text=REPLACEMENT._argv_value(command, "--continuation-text"))
        return plan, UC.turn_prompt(args, plan, "", BRIEF, self.jobs)

    def assert_request_order(self, prompt, *texts):
        for text in texts:
            self.assertEqual(prompt.count(text), 1, prompt)
        positions = [prompt.index(text) for text in texts]
        self.assertEqual(positions, sorted(positions))

    def test_two_corrections_in_the_first_turn_survive_a_harness_change(self):
        answer_a, answer_b = "Fixture A requires the original region.", "Fixture B adds the alternate region."
        self.interrupted(blocked=True)
        corrected = self.run_correction(answer_a)
        self.assertTrue(DC.close_attempt_row(self.jobs, corrected, "dead-worker-blocked",
                                             evidence={"failure_class": "blocked"}))
        self.target_harness = "claude"
        self.run_correction(answer_b)
        plan, prompt = self.replacement_prompt()
        self.assertEqual(plan.row_value, "fresh:harness-changed")
        self.assert_request_order(prompt, answer_a, answer_b)

    def test_a_later_turn_carries_only_its_requests_after_a_missing_session_and_capacity_retry(self):
        earlier, original = "Fixture from the completed first turn.", "Original request of turn two."
        answer_a, answer_b = "Fixture A requires the original region.", "Fixture B adds the alternate region."
        self.interrupted()
        previous = self.run_correction(earlier)
        self.assertTrue(DC.close_attempt_row(self.jobs, previous, "completed-marker",
                                             evidence={"failure_class": "pass"}))
        before = self.jobs.read_text()
        entry = UC.submit(self.jobs, self.route["route_id"], original)["entry"]
        self.aid = UC.attempt_id_for(self.route["route_id"], "unit", entry["id"])
        self.source["attempt_id"] = self.aid
        self.source["replacement_input_argv"] += ["--continues-attempt-id", previous, "--turn", "2",
                                                  "--continuation-text", original]
        self.interrupted(turn="2", continues_attempt_id=previous)
        self.jobs.write_text(before + self.jobs.read_text())

        corrected = self.run_correction(answer_a)
        self.assertTrue(DC.close_attempt_row(self.jobs, corrected, "dead-worker-blocked",
                                             evidence={"failure_class": "blocked"}))
        latest = self.run_correction(answer_b)
        plan, _ = self.replacement_prompt()
        self.assertEqual(plan.row_value, "fresh:session-missing")
        resumed = UC.SessionPlan("resumed", "", "fixture", "", "")
        for plan in (plan, resumed):
            with self.subTest(session=plan.row_value):
                _, prompt = self.replacement_prompt(plan)
                self.assert_request_order(prompt, original, answer_a, answer_b)
                self.assertNotIn(earlier, prompt)

        self.assertTrue(DC.close_attempt_row(self.jobs, latest, "dead-capacity",
                                             evidence={"failure_class": "capacity"}))
        result = W.start_work(self.route, self.path, self.jobs, run=self.launch)
        self.assertEqual(result["state"], "running", result)
        _, retry = self.replacement_prompt()
        with self.subTest(session="capacity retry"):
            self.assert_request_order(retry, original, answer_a, answer_b)
            self.assertNotIn(earlier, retry)

    def test_an_unproven_outcome_is_preserved_when_the_corrected_turn_starts(self):
        source = self.interrupted(blocked=True)
        R.close_route(self.route, self.path, jobs=self.jobs)
        outcome = self.path.with_suffix(".outcome.json")
        history = outcome.read_bytes()
        self.assertFalse(json.loads(history)["terminal_gate_proven"])
        self.assert_continued(source)
        retained, = self.path.parent.glob(f"{self.path.stem}.superseded-*.outcome.json")
        self.assertEqual(retained.read_bytes(), history)
        self.assertFalse(outcome.exists())

    def archived(self):
        """The route closed long ago: its settled row is in the registry archive only."""
        import dispatch_registry_archive as ARCHIVE
        source = self.interrupted(blocked=True)
        R.close_route(self.route, self.path, jobs=self.jobs)
        ARCHIVE._archive(self.jobs.parent, self.jobs, self.jobs.read_text().splitlines(), 1)
        self.jobs.write_text("")
        segment, = (self.jobs.parent / "archive").glob("registry-*/rows.jsonl")
        return source, segment

    def test_a_correction_of_an_archived_unit_route_starts_its_next_turn(self):
        source, _segment = self.archived()
        self.assert_continued(source)

    def test_a_correction_never_says_not_started_while_the_archive_cannot_be_read(self):
        source, segment = self.archived()
        rows = segment.read_bytes()
        segment.unlink()
        segment.mkdir()                                  # reading it is an OSError
        for text in (self.correction, None):
            with self.subTest(text=text):
                code, result = W.correct_unit_route(self.route, self.path, self.jobs, text, run=self.launch)
                self.assertEqual((code, result["state"], result["reason"]),
                                 (69, "not-admitted", "registry-archive-unreadable"))
        self.assertEqual((self.commands, UC.entries(self.jobs, self.route["route_id"])), ([], []))
        segment.rmdir()
        segment.write_bytes(rows)
        self.assert_continued(source)                    # the same command, once it reads again

    def test_restart_reuses_the_claim_after_interruption_before_registration(self):
        self.interrupted(blocked=True)
        R.close_route(self.route, self.path, jobs=self.jobs)
        outcome = self.path.with_suffix(".outcome.json")
        previous = outcome.read_bytes()

        def interrupt(command, **kwargs):
            self.commands.append(command)
            raise subprocess.TimeoutExpired(command, 1)

        _, retained = self.correct(run=interrupt)
        self.assertEqual((retained["reason"], retained["retained"]), ("replacement-launch-timeout", True))
        self.assertEqual(outcome.read_bytes(), previous)
        self.assertEqual(len(W._rows(self.jobs)), 1)
        resume = W.start_work(self.route, self.path, self.jobs, run=self.launch)
        self.assertEqual(resume["state"], "running", resume.get("reason"))
        self.assertEqual(len(self.commands), 2)
        self.assertEqual(self.commands[0], self.commands[1])

    def test_restart_claims_the_same_open_registration(self):
        self.interrupted()
        _, result = self.correct(run=lambda command, **kw: self.launch(command, start=False, **kw))
        self.assertTrue(result["retained"])
        resume = W.start_work(self.route, self.path, self.jobs, run=self.launch)
        self.assertEqual(resume["state"], "running", resume.get("reason"))
        self.assertEqual(len(W._rows(self.jobs)), 2)
        self.assertEqual(self.commands[0], self.commands[1])

    def test_correct_and_start_share_one_successor_in_parallel(self):
        self.interrupted(blocked=True)
        entered, release = Event(), Event()
        concurrent = []

        def delayed_launcher(command, **kwargs):
            concurrent.append(command)
            entered.set()
            self.assertTrue(release.wait(15))
            return subprocess.CompletedProcess(command, 65, "check=failed\nchild_spawned=0\n", "")

        with ThreadPoolExecutor(max_workers=1) as pool:
            correction = pool.submit(self.correct, run=delayed_launcher)
            try:
                self.assertTrue(entered.wait(15), "correction did not reach the launcher")
                resume = W.start_work(self.route, self.path, self.jobs, run=self.launch)
            finally:
                release.set()
            code, corrected = correction.result(timeout=15)
        self.assertEqual((code, resume["state"], corrected["state"]), (0, "running", "running"))
        self.assertEqual(concurrent, self.commands)
        self.assertEqual(corrected["unit_attempt_id"], resume["unit_attempt_id"])
        self.assertEqual(len(W._rows(self.jobs)), 2)

    def test_a_correction_waits_for_quiescence_and_a_late_result(self):
        self.interrupted()
        with mock.patch("route_parent_close.owner_continuation_processes", return_value=(
                DC.ProcessQuiescence("unverifiable", "fixture-unknown"), [])):
            _, retained = self.correct()
        self.assertEqual((retained["reason"], retained["retained"]), ("replacement-process-unverifiable", True))
        self.log.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text":
                            f"artifact: {self.report}\nverdict: PASS\nblocker: none"}})
                            + '\n{"type": "turn.completed"}\n')
        resume = W.start_work(self.route, self.path, self.jobs, run=self.launch)
        self.assertEqual(resume.get("reason"), "replacement-result-settlement-required")
        self.assertIsNone(REPLACEMENT.source_reservation(self.jobs, self.aid))
        self.assertEqual(self.commands, [])

    def test_a_marker_for_the_interrupted_attempt_still_owns_settlement(self):
        self.interrupted()
        marker = R.completion_dir(self.route["route_id"], jobs=self.jobs) / "unit.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
                                      "node_id": "unit", "attempt_id": self.aid, "verdict": "PASS"}))
        _, result = self.correct()
        self.assertEqual(result.get("reason"), "replacement-result-settlement-required")
        self.assertEqual(self.commands, [])


class UnitCapacityStartTest(UnitLegBase):
    def test_governor_refusal_before_registration_keeps_the_original_slot(self):
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        jobs.touch()

        def refuse(command, **kwargs):
            self.assertIn(W.attempt_id(route, "unit"), command)
            return subprocess.CompletedProcess(command, 75,
                "check=failed\nreason=model-worker-governor-denied\nretryable=1\nrefusal=rolling-start-budget\n"
                "worker_class=dispatch\nretry_after_seconds=30\nchild_spawned=0\n", "")

        with mock.patch.object(W, "prepare_task_request", return_value=None):
            receipt = W.start_work(route, path, jobs, run=refuse)
        self.assertEqual((receipt["state"], receipt["reason"]), ("waiting-capacity", "launch-capacity-wait"))
        self.assertFalse(receipt["spawned"])
        self.assertEqual(jobs.read_text(), "")

    def test_registered_capacity_pause_is_not_a_compose_again(self):
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        aid = W.attempt_id(route, "unit")
        jobs.write_text(self.leg_row(route, path, status="done", launch_started="1",
                                    artifact_root=route["artifact_root"], failure_class="capacity",
                                    note="dead-capacity"))
        hold = {"state": "needs-attention", "reason": "replacement-capacity-wait",
                "harness": "claude", "source_attempt_id": aid, "retry_at": "2099-01-01T00:00:00Z"}
        with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                mock.patch.object(W, "join_selected_attempts", return_value={"state": "ready", "children": []}), \
                mock.patch.object(W, "_outcome", return_value={"classification": "failure"}), \
                mock.patch("dispatch_replacement.advance", return_value=hold) as advance, \
                mock.patch("capacity_auto_resume.arm", return_value=None):
            receipt = W.start_work(route, path, jobs)
        self.assertEqual((receipt["state"], receipt["reason"]), ("waiting-capacity", "unit-capacity-wait"))
        self.assertEqual(receipt["source_attempt_id"], aid)
        self.assertEqual(receipt["retry_at"], hold["retry_at"])
        advance.assert_called_once()


class UnitNeverStartedLegTest(UnitLegBase):
    """2026-12-01: read-only legs went to OpenCode workers whose launcher closed them before the worker
    spawned (its limit check got no answer from the runtime on a stalled NAS). Each start still said
    `running`, so the calling session waited for an answer that could not come and closed the route by hand."""
    REASON = "opencode-runtime-inspection-failed"

    def setUp(self):
        super().setUp()
        self.route, self.path = self.unit_route()
        self.jobs = Path(self.root) / "jobs.log"
        self.jobs.write_text("")
        self.commands = []

    def closing_launch(self, command, **kwargs):
        """The launcher registers the leg, then closes it before spawning (exit 69, as the OpenCode one does)."""
        self.commands.append(command)
        aid = command[command.index("--attempt-id") + 1]
        with self.jobs.open("a") as stream:
            stream.write(self.leg_row(self.route, self.path, status="done", harness="opencode",
                                      launch_claimed="0", launch_outcome="never-launched",
                                      note="dead-" + self.REASON))
        return subprocess.CompletedProcess(command, 69, f"check=failed\nreason={self.REASON}\n"
            "detail=cannot inspect installed OpenCode model limits: timed out after 30 seconds\n"
            f"attempt_id={aid}\nchild_spawned=0\n", "")

    def test_a_leg_closed_before_its_worker_spawned_is_reported_now_not_followed(self):
        import native_subagent_redirect as redirect
        join = mock.Mock(return_value={"state": "pending", "children": []})   # what the start saw that day
        with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                mock.patch.object(W, "prepare_task_request", return_value=None), \
                mock.patch.object(W, "join_selected_attempts", join):
            first = W.start_work(self.route, self.path, self.jobs, run=self.closing_launch)
            again = W.start_work(self.route, self.path, self.jobs, run=self.closing_launch)
        for receipt in (first, again):
            self.assertEqual((receipt["state"], receipt.get("reason"), receipt.get("launch_reason")),
                             ("needs-attention", "unit-launch-not-started", self.REASON), receipt)
            self.assertEqual((receipt["required_action"], receipt["parent_next"]), ("compose-again", "compose"))
            self.assertIn("--unit qa/code-review", receipt["parent_next_command"])
            self.assertIn("nothing ran", receipt["next_step"])
            # A subagent call that started it is not held: it runs natively, for a person or a worker.
            self.assertFalse(redirect.registered(receipt))
            self.assertFalse(redirect.registered(receipt, worker=True))
        self.assertEqual(len(self.commands), 1)          # the later start launches nothing
        join.assert_not_called()
        # The closed row's own notice names the same reason (the shared follow-up line, all three carriers).
        row = W._rows(self.jobs)[W.attempt_id(self.route, "unit")][1]
        self.assertEqual(JOIN.unit_leg_reason_line(row),
                         f"Reason: the worker did not start ({self.REASON}); nothing ran.")
        # Only that row gets the line: not a leg that ran, nor one somebody stopped.
        self.assertEqual(JOIN.unit_leg_reason_line({k: v for k, v in row.items() if k != "launch_outcome"}), "")
        self.assertEqual(JOIN.unit_leg_reason_line({**row, "failure_class": "cancelled"}), "")

    def test_a_leg_stopped_before_its_worker_spawned_stays_a_stop(self):
        # A person's stop can land while the launcher is still before spawn (the same slow check); the
        # launcher then marks its own failure on the already closed row. That is a stop, not a failed
        # start: the receipt stays `cancelled`, a subagent call is held, and nothing is offered to run again.
        import native_subagent_redirect as redirect
        import route_parent_close

        def stopped_launch(metadata):
            def launch(command, **kwargs):
                self.commands.append(command)
                aid = command[command.index("--attempt-id") + 1]
                with self.jobs.open("a") as stream:
                    stream.write(self.leg_row(self.route, self.path, status="done", harness="opencode",
                                              launch_claimed="0", launch_outcome="never-launched", **metadata))
                return subprocess.CompletedProcess(
                    command, 69, f"check=failed\nreason={self.REASON}\nattempt_id={aid}\nchild_spawned=0\n", "")
            return launch

        cancelled = JOIN.CurrentDeliveryState(None, "", "", "", "done", "CANCELLED", True, 0, False,
                                              cancelled=True, cancellation_requested=True)
        stopped = JOIN.CurrentDeliveryState(None, "", "", "", "done", "", True, 0, False)
        for end, state, metadata in (
            ("parent close", cancelled, {"note": "cancelled-by-parent", "failure_class": "cancelled",
                                         "parent_close_requested": "1", "parent_close_settled": "1"}),
            ("Fleet stop", stopped, {"note": route_parent_close.STOP_NOTE, **route_parent_close.STOP_EVIDENCE}),
        ):
            with self.subTest(end=end):
                self.jobs.write_text("")
                self.commands.clear()
                run = stopped_launch(metadata)
                with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                        mock.patch.object(W, "prepare_task_request", return_value=None), \
                        mock.patch.object(W, "join_selected_attempts", return_value={"state": "ready"}), \
                        mock.patch.object(W, "current_delivery_state", return_value=state):
                    first = W.start_work(self.route, self.path, self.jobs, run=run)
                    again = W.start_work(self.route, self.path, self.jobs, run=run)
                for receipt in (first, again):
                    self.assertEqual((receipt["state"], receipt["parent_next"]), ("cancelled", "inspect-receipt"),
                                     receipt)
                    self.assertTrue(redirect.registered(receipt))
                    self.assertTrue(redirect.registered(receipt, worker=True))
                self.assertEqual(len(self.commands), 1)
                row = W._rows(self.jobs)[W.attempt_id(self.route, "unit")][1]
                self.assertEqual(JOIN.unit_leg_reason_line(row), "")


class UnitTupleTest(UnitLegBase):
    def test_the_binding_takes_its_axes_from_the_recipe_and_the_unit_head(self):
        route, path = self.unit_route()
        binding = BINDING.derive_frame_route_binding(
            path, worktree=route["cwd"], capability="unit", capability_mode="default", intensity="quick",
            harness="claude", route_node="unit")
        self.assertEqual((binding.worker_type, binding.unit, binding.dispatch_depth, binding.route_node),
                         ("review", "qa/code-review", 1, "unit"))
        self.assertEqual(binding.completion_gate, "unit-complete")
        # A unit route's leg is not an owner: the quick owner binding still refuses it by name.
        with self.assertRaises(BINDING.OwnerRouteBindingError):
            BINDING.derive_quick_owner_binding(path, worktree=route["cwd"], capability="unit",
                                               capability_mode="default", intensity="quick", harness="claude")

    def test_the_attempt_policy_reads_the_sealed_leg_and_admits_one_attempt(self):
        route, path = self.unit_route()
        policy = headless_attempt_policy(
            route_file=str(path), route_node="unit", intensity="quick", harness="claude", dispatch_depth=1,
            parent_slug=None, execution_surface="registered-headless", registered_worker=True, fallback_hop=None,
            fallback_ordinal=0, parent_harness="claude", parent_transport="headless", parent_sandbox="default",
            launch_authority="conductor")
        self.assertTrue(policy["quick"])
        self.assertEqual(policy["fallback_hop"], "same-harness-headless")

    def test_a_leg_that_is_not_the_unit_heads_is_refused(self):
        route, path = self.unit_route()
        route["nodes"][0]["worker_type"] = "stage"       # not what the unit head makes of the leg
        forged = Path(self.root) / "forged.json"
        forged.write_text(json.dumps(route))
        self.assertIsNone(BINDING._unit_leg_axes({"unit": "qa/does-not-exist"}))
        with self.assertRaises(BINDING.OwnerRouteBindingError):
            BINDING.derive_frame_route_binding(
                forged, worktree=route["cwd"], capability="unit", capability_mode="default", intensity="quick",
                harness="claude", route_node="unit")


class BlockingReviewEndTest(UnitLegBase):
    """A review that ended FAIL with its report is finished work (the most common end of a PR review):
    the runtime reads it as a pass whose judgment on the subject is negative, as it does for an audit."""
    REPORT = ("# Review\n\nFinal verdict: changes requested — head abc1234\n\n## Blocking findings\n\n- HB-BLOCKER: empty list ignored\n\n"
              "## Verification\n\n- Read the diff\n")

    def setUp(self):
        super().setUp()
        self.route, self.path = self.unit_route()
        self.attempt = W.attempt_id(self.route, "unit")
        self.report = Path(self.root) / "report.md"
        self.report.write_text(self.REPORT)
        self.worktree = Path(self.route["cwd"])

    def write(self, text):
        self.report.write_text(text)

    def log(self, verdict="FAIL", blocker="HB-BLOCKER empty list ignored", artifact=None, harness="claude"):
        text = f"artifact: {artifact or self.report}\nverdict: {verdict}\nblocker: {blocker}"
        log = Path(self.root) / f"leg-{harness}.jsonl"
        rows = {
            "claude": [{"type": "result", "subtype": "success", "is_error": False, "result": text}],
            "codex": [{"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                      {"type": "turn.completed"}],
            "opencode": [{"type": "text", "part": {"text": text}}, {"type": "step_finish", "part": {"reason": "stop"}}],
        }
        log.write_text("".join(json.dumps(row) + "\n" for row in rows[harness]))
        return log

    def binding(self, **extra):
        meta = DC.parse_registry_metadata(self.leg_row(self.route, self.path, status="done",
                                                        log_file=str(self.log()), **extra).split("\t")[5].strip())
        return meta

    def terminal(self, binding=None, **log):
        binding = binding or self.binding()
        return TERMINAL.inspect_terminal_attempt(
            self.log(**log), worktree=self.worktree, artifact_root_metadata=self.route["artifact_root"],
            worker_type=binding["worker_type"], artifact_binding=binding)

    def test_the_end_leg_with_a_report_reads_as_a_pass_with_a_negative_assessment(self):
        view = self.terminal()
        self.assertEqual((view["verdict"], view["assessment_verdict"], view["failure_class"]), ("PASS", "FAIL", "pass"))
        self.assertEqual((view["failure_note"], view["blocker_reason"]), ("", "none"))
        self.assertNotIn("review_verdict_conflict", view)      # the envelope said FAIL: no PASS contradicts its report
        carrier, extra = TERMINAL.carrier_terminal_note(
            self.log(), worktree=self.worktree, artifact_root_metadata=self.route["artifact_root"],
            worker_type="review", artifact_binding=self.binding())
        self.assertEqual((carrier["verdict"], extra["reconcile_reason"]), ("PASS", "completed-audit-with-findings"))

    def test_fail_heading_closes_the_cycle_and_correct_starts_the_same_review(self):
        import artifact_producer
        import retained_review_completion

        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
                probe = {**T.registered_headless()["candidates"][0], "harness": harness}
                route, path = self.unit_route(slug=f"unit-findings-{harness}",
                                              registered_headless_evidence={"candidates": [probe]})
                node = route["nodes"][0]
                attempt = W.attempt_id(route, "unit")
                launch_env = artifact_producer.prepare_route_artifact_env(path, start=True, jobs=self.jobs)
                report = Path(launch_env["AGENT_ARTIFACT_OUTPUT_DIR"]) / "units/unit/report.md"
                report.parent.mkdir(parents=True)
                body = self.REPORT + "\n## Verdict: FAIL\n"
                report.write_text(body)
                log = self.log(artifact=report, harness=harness)
                row = self.leg_row(
                    route, path, harness=harness, artifact_root=route["artifact_root"], log_file=str(log),
                    launch_started="1", launch_outcome="reaped-before-publish",
                    fallback_hop="same-harness-headless", capability_mode="default", intensity="quick",
                    registry_digest=route["registry_digest"], completion_gate=node["completion_gate"],
                    write_scope=";".join(node["write_scope"]))
                self.jobs.write_text(row.replace("\t/w\t/w\t", f"\t{route['cwd']}\t{route['cwd']}\t"))
                args = SimpleNamespace(capability="unit", worker_type="review", dispatch_depth=1,
                                       route_file=str(path), route_node="unit", attempt_id=attempt)
                artifact_producer.bind_owner_launch(args, self.jobs, environ=launch_env)
                # A FAIL heading on another report cannot borrow the exact handoff.
                other = report.with_name("other.md")
                other.write_text(body)
                with self.assertRaisesRegex(ValueError, "completion-evidence-verdict-not-pass"):
                    R.complete_node(route, node, "unit", other, self.jobs, attempt)
                other.unlink()
                self.log(verdict="PASS", blocker="none", artifact=report, harness=harness)
                with self.assertRaisesRegex(ValueError, "completion-evidence-verdict-not-pass"):
                    R.complete_node(route, node, "unit", report, self.jobs, attempt)
                self.log(artifact=report, harness=harness)

                joined = JOIN.settle_finished_attempt(self.jobs, JOIN.exact_attempt_row(self.jobs, attempt))
                status, meta = W._rows(self.jobs)[attempt]
                self.assertTrue(joined["closed"], (joined, DTC.owner_completion_state(self.jobs, status, meta)))
                self.assertEqual(meta["note"], "completed-marker")
                self.assertFalse(retained_review_completion.candidate(self.jobs, attempt))
                outcome_path = path.with_suffix(".outcome.json")
                self.assertTrue(json.loads(outcome_path.read_text())["terminal_gate_proven"])
                cycle = artifact_producer.read_cycle_record(self.root, launch_env["AGENT_ARTIFACT_CYCLE_ID"])
                self.assertEqual(cycle["state"], "sealed")
                self.assertIn("지적 사항 있음(검토 대상의 통과가 아님)", work_intent.sealed_summary(meta, attempt))

                marker = Path(meta["completion_marker"])
                report.write_text(body + "\nReplaced after completion.\n")
                self.assertEqual(DC.gate_currency(route, node, marker, jobs=self.jobs).reason,
                                 "completion-evidence-verdict-not-pass")
                report.write_text(body)

                launches = []

                def launch(command, **_kwargs):
                    launches.append(command)
                    self.assertEqual(REPLACEMENT._argv_value(command, "--route-evidence"), str(path))
                    self.assertEqual(REPLACEMENT._argv_value(command, "--continues-attempt-id"), attempt)
                    with self.jobs.open("a") as handle:
                        handle.write(self.leg_row(route, path, status="open", harness=harness,
                                                  attempt_id=REPLACEMENT._argv_value(command, "--attempt-id"), turn="2",
                                                  continues_attempt_id=attempt, launch_started="1"))
                    return subprocess.CompletedProcess(command, 0, "check=ok\nchild_spawned=1\n", "")

                with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                     mock.patch.object(W, "require_route_parent"), \
                     mock.patch.object(W, "join_selected_attempts", return_value={"state": "pending", "children": []}):
                    code, receipt = W.correct_unit_route(route, path, self.jobs, "Fixed, please check again", run=launch)
                self.assertEqual((code, receipt.get("turn"), receipt.get("retained")), (0, 2, False), receipt)
                self.assertEqual(len(launches), 1)

    def test_only_a_report_that_opens_on_a_supported_negative_judgment_is_promoted(self):
        promoted = {
            "changes requested": self.REPORT,
            "matching FAIL heading": self.REPORT + "\n## Verdict: FAIL\n",
            "negative verdict with a commit and a note":
                "# R\n\nFinal verdict: changes needed — head abc1234 (one blocking finding)\n\n- A: bad\n",
            "Korean negative verdict with a commit": "# R\n\n최종 판정: 고칠 것 있음 — head abc1234\n\n- A: bad\n",
            "changes requested, Korean": "# 검토\n\n최종 판정: 수정 후 병합 — head abc1234\n\n- 빈 목록을 무시한다\n",
            "a held review": "# R\n\nFinal verdict: hold — head abc1234\n\n- A: bad\n",
            # Where there is no repository the review has no head to name; a unit leg's report still counts.
            "no head named": "# R\n\nFinal verdict: changes requested\n\n- A: bad\n",
            "no head named, Korean": "# R\n\n최종 판정: 수정 후 병합\n\n- A: bad\n",
            "a held review, no head": "# R\n\n최종 판정: 보류.\n\n- A: bad\n",
            "a hyphen for the dash": "# R\n\nFinal verdict: changes requested - head abc1234\n\n- A: bad\n",
            "an en dash for the dash": "# R\n\nFinal verdict: changes requested – head abc1234\n\n- A: bad\n",
            "the whole line in backticks": "# R\n\n`Final verdict: changes requested — head abc1234`\n\n- A: bad\n",
            "the placeholder left as written": "# R\n\nFinal verdict: changes requested — head <sha>\n\n- A: bad\n",
            # (라) The same verdict in both forms on one line, as the instruction names both (an observed review report, 11-26).
            "both forms on one line": ("## 📋 Code Review Results\n\nFinal verdict: changes requested — head "
                                       "08937a052edef9ca9fbd9d67fb3b4e7a3e26c4a9 · 최종 판정: 수정 후 병합 — head 08937a0\n\n- A: bad\n"),
            "both forms, no head": "# R\n\nFinal verdict: changes requested · 최종 판정: 수정 후 병합\n\n- A: bad\n",
        }
        for name, text in promoted.items():
            with self.subTest(name):
                self.write(text)
                view = self.terminal()
                self.assertEqual((view["verdict"], view["assessment_verdict"], view["failure_class"]),
                                 ("PASS", "FAIL", "pass"))
        # The same FAIL end whose report does not open on one: a failed end as before, with the
        # review_blocking note a sealed leg's reader answers with the confirm notice and `compose-again`.
        stays = {
            "a report that says no review was done": "# Review\n\nCould not perform the review: the diff was not available.\n",
            "an empty report": "",
            "a report that declares a pass": "# Review\n\n## verdict: PASS\n\nNo blocking issues.\n",
            "a report that declares BLOCKED": "# Review\n\n## verdict: BLOCKED\n\nThe diff was not available.\n",
            "a BLOCKED heading paired with a negative opening":
                "# R\n\nFinal verdict: changes requested — head abc1234\n\n## Verdict: BLOCKED\n",
            "a report that says mergeable": "# R\n\nFinal verdict: mergeable — head abc1234\n\n- fine\n",
            "a PASS headline with a head": "# R\n\nFinal verdict: PASS — head abc1234\n\n- fine\n",
            "suggestions only": "# R\n\nFinal verdict: 🟡 1 suggestion — head abc1234\n",
            "opposite verdicts without separator spacing":
                "# R\n\nFinal verdict: changes needed — head abc1234·Final verdict: PASS\n",
            "review inconclusive": "# R\n\nFinal verdict: inconclusive\n",
            "review could not run": "# R\n\n최종 판정: 검토하지 못함 — 자료 없음\n",
            "explicitly blocked at the named head": "# R\n\nFinal verdict: BLOCKED — head abc1234\n",
            "no verdict beside the named head": "# R\n\nFinal verdict: — head abc1234\n",
            "a verdict of its own tokens only": "# Review\n\nFinal verdict: issues\n\n- A: bad\n",
            "a mergeable verdict without a head": "# R\n\nFinal verdict: mergeable\n\n- fine\n",
            "a verdict with a note after it": "# R\n\nFinal verdict: changes requested (2 blocking)\n\n- A: bad\n",
            "a line that is not a verdict": "# R\n\nI think this needs changes requested.\n\n- A: bad\n",
            "two different verdicts on one line":
                "# R\n\nFinal verdict: mergeable — head abc1234 · 최종 판정: 수정 후 병합 — head abc1234\n\n- A: bad\n",
            "two different closed verdicts without a head":
                "# R\n\nFinal verdict: changes requested · 최종 판정: 보류\n\n- A: bad\n",
        }
        for name, text in stays.items():
            with self.subTest(name):
                self.write(text)
                view = self.terminal()
                self.assertNotIn("assessment_verdict", view)
                self.assertEqual(view["verdict"], "FAIL")
                self.assertNotEqual(view["failure_class"], "pass")
                self.assertEqual(view["failure_note"], TERMINAL.REVIEW_BLOCKING_NOTE)

    def test_an_audit_owner_still_needs_the_head(self):
        self.write("# R\n\nFinal verdict: changes requested\n\n- A: bad\n")
        self.assertIsNone(TERMINAL.closed_review_kind(self.report))
        self.write("# R\n\nFinal verdict: changes requested — head abc1234\n\n- A: bad\n")
        self.assertEqual(TERMINAL.closed_review_kind(self.report), "fix")

    def test_one_verdict_in_both_forms_reads_as_that_verdict_and_two_verdicts_as_none(self):
        both = {"fix": "Final verdict: changes requested — head abc1234 · 최종 판정: 수정 후 병합 — head abc1234",
                "merge": "최종 판정: 병합 가능 — head abc1234 · Final verdict: mergeable — head abc1234.",
                "hold": "Final verdict: hold — head abc1234 · 최종 판정: 보류 — head abc1234"}
        for kind, line in both.items():
            with self.subTest(kind):
                self.write(f"# R\n\n{line}\n\n- A\n")
                self.assertEqual(TERMINAL.closed_review_kind(self.report), kind)
        for line in ("Final verdict: mergeable — head abc1234 · 최종 판정: 수정 후 병합 — head abc1234",
                     "Final verdict: changes requested — head abc1234 · see below",
                     "Final verdict: changes requested — head abc1234 · 최종 판정: 수정 후 병합"):
            with self.subTest(line):
                self.write(f"# R\n\n{line}\n\n- A\n")
                self.assertIsNone(TERMINAL.closed_review_kind(self.report))

    def test_the_verdict_line_table(self):
        # 🟡1 (the PR #1859 review's table): what each line reads as. `kind` is the closed verdict an audit or a
        # disposition handoff reads (`closed_review_kind`); `negative` is what a unit review's FAIL end needs.
        h = "abc1234"
        fix, fix_ko = f"Final verdict: changes requested — head {h}", f"최종 판정: 수정 후 병합 — head {h}"
        merge, merge_ko = f"Final verdict: mergeable — head {h}", f"최종 판정: 병합 가능 — head {h}"
        table = [
            ("fix·fix (en·ko)", f"{fix} · {fix_ko}", "fix", True),
            ("merge·merge", f"{merge} · {merge_ko}", "merge", False),
            ("fix·hold (two negatives)", f"{fix} · 최종 판정: 보류 — head {h}", None, True),
            ("fix·merge", f"{fix} · {merge_ko}", None, False),
            ("merge·fix", f"{merge} · {fix_ko}", None, False),
            ("fix · note", f"{fix} · 2 blocking", None, True),
            ("fix heads differ", f"{fix} · 최종 판정: 수정 후 병합 — head def5678", None, True),
            ("three reviewed heads", f"{fix} / 32de8ca / d4c5ada (details)", None, True),
            ("fix·fix no head", "Final verdict: changes requested · 최종 판정: 수정 후 병합", None, True),
            ("fix·fix one head", f"{fix} · 최종 판정: 수정 후 병합", None, True),
            ("conditional", f"Final verdict: changes requested if CI fails — head {h}", None, True),
            ("U+2022 bullet", f"{fix} • {fix_ko}", None, True),
            ("U+30FB katakana", f"{fix} ・ {fix_ko}", None, True),
            ("no spaces ·", f"{fix}·{fix_ko}", None, True),
            ("quote >", f"> {fix} · {fix_ko}", None, False),
            ("backticked whole", f"`{fix} · {fix_ko}`", None, True),
            ("each backticked", f"`{fix}` · `{fix_ko}`", None, True),
            ("bold each", f"**{fix}** · **{fix_ko}**", "fix", True),
            ("trailing period each", f"{fix}. · {fix_ko}.", "fix", True),
            ("three parts", f"{fix} · {fix_ko} · {fix}", "fix", True),
            ("dash - no head ·", f"Final verdict: changes requested - head {h} · 최종 판정: 수정 후 병합", None, True),
            ("a short and a full head of one commit", f"Final verdict: changes requested — head {h}def0 · {fix_ko}",
             "fix", True),
            ("two lines ko/en", f"{fix_ko}\n{fix}", "fix", True),
            ("two lines merge ko/en", f"{merge_ko}\n{merge}", "merge", False),
        ]
        for name, line, kind, negative in table:
            with self.subTest(name):
                self.write(f"# R\n\n{line}\n\n- A\n")
                self.assertEqual((TERMINAL.closed_review_kind(self.report),
                                  TERMINAL._opens_on_negative_verdict(self.report)), (kind, negative))

    def test_the_verdict_conflict_check_still_runs_for_an_end_that_is_not_promoted(self):
        self.write("# Review\n\n## verdict: FAIL\n\n- A: bad\n")
        view = self.terminal(verdict="PASS", blocker="none")       # a PASS envelope over a FAIL report
        self.assertEqual(view["review_verdict_conflict"], "artifact-fail-envelope-pass")
        self.assertNotIn("assessment_verdict", view)

    def test_every_other_end_keeps_the_reading_it_had(self):
        cases = {
            "a staged review worker (no leg seal)": ({"workflow_completion": ""}, {}),
            "a depth-2 review": ({"dispatch_depth": "2"}, {}),
            "a frame leg": ({"worker_type": "frame"}, {}),
            "a dead leg": ({"note": "dead-worker-fail"}, {}),
            "the leg did not work (BLOCKED)": ({}, {"verdict": "BLOCKED", "blocker": "cannot read the diff"}),
            "no report named": ({}, {"artifact": "-"}),
            "a report that is not there": ({}, {"artifact": Path(self.root) / "absent.md"}),
        }
        for name, (extra, log) in cases.items():
            with self.subTest(name):
                view = self.terminal(self.binding(**extra), **log)
                self.assertNotIn("assessment_verdict", view)
                self.assertNotEqual(view.get("failure_class"), "pass")

    def test_a_review_of_another_route_is_not_promoted(self):
        # The route record is read from the sealed file: a staged route's review (not a unit route) stays a failure.
        staged = json.loads(self.path.read_text())
        staged["capability"] = "autopilot-code"
        other = Path(self.root) / "other-route.json"
        other.write_text(json.dumps(staged))
        view = self.terminal(self.binding(route_file=str(other)))
        self.assertNotIn("assessment_verdict", view)

    def test_the_sealed_summary_says_the_review_completed_with_findings(self):
        t = work_intent.ui_translator()
        meta = self.binding()
        slot = DTC.terminal_slot(Path(self.route["artifact_root"]), self.route["route_id"], self.attempt)
        slot.mkdir(parents=True)
        self.jobs.write_text(self.leg_row(self.route, self.path, status="done", log_file=str(self.log())))
        request = SimpleNamespace(route_file=self.path, jobs=self.jobs, owner_attempt_id=self.attempt)
        with mock.patch.object(DTC, "_completion_cost", return_value=None):
            DTC._seal_completion_summary(request, self.route, str(self.report), slot)
        text = work_intent.sealed_summary(meta, self.attempt)
        self.assertIn(t("completion.result_audit_findings"), text)
        self.assertIn(t("completion.verdict", verdict="changes requested — head abc1234"), text)
        self.assertIn("HB-BLOCKER: empty list ignored", text)
        self.assertIn(str(self.report), text)
        self.jobs.write_text(self.leg_row(self.route, self.path, status="done", log_file=str(self.log())))
        body = JOIN.completion_followup_text(
            {"children": [{"attempt_id": self.attempt, "required_action": "advance-completed"}]}, jobs=str(self.jobs))
        self.assertIn(text, body)
        self.assertNotIn("inspect-done-failure", body)
        for frame_word in ("current frame results", "a failed frame", "start --route"):
            self.assertNotIn(frame_word, body)

    def test_the_sealed_summary_shows_the_reviewed_commit_beside_the_verdict(self):
        slot = DTC.terminal_slot(Path(self.route["artifact_root"]), self.route["route_id"], self.attempt)
        slot.mkdir(parents=True)
        self.jobs.write_text(self.leg_row(self.route, self.path, status="done", log_file=str(self.log())))
        request = SimpleNamespace(route_file=self.path, jobs=self.jobs, owner_attempt_id=self.attempt)
        with mock.patch.object(DTC, "_completion_cost", return_value=None):
            DTC._seal_completion_summary(request, {**self.route, "seen": {"commit": "abc1234" + "0" * 33}},
                                         str(self.report), slot)
        t = work_intent.ui_translator()
        lines = (slot / work_intent.SUMMARY_NAME).read_text(encoding="utf-8").splitlines()
        verdict = lines.index(t("completion.verdict", verdict="changes requested — head abc1234"))
        self.assertEqual(lines[verdict + 1], t("completion.seen", commit="abc1234", notes=""))

    def test_a_review_that_is_not_promoted_names_its_report_and_no_frame(self):
        self.write("# Review\n\nCould not perform the review: the diff was not available.\n")
        self.jobs.write_text(self.leg_row(self.route, self.path, status="done", log_file=str(self.log())))
        body = JOIN.completion_followup_text(
            {"children": [{"attempt_id": self.attempt, "required_action": "inspect-done-failure"}]}, jobs=str(self.jobs))
        self.assertIn(f"Report: {self.report}", body)
        self.assertIn("start --route", body)            # the same handle as before
        for frame_word in ("current frame results", "a failed frame"):
            self.assertNotIn(frame_word, body)
        meta = DC.parse_registry_metadata(self.leg_row(self.route, self.path, status="done",
                                                        log_file=str(self.log())).split("\t")[5].strip())
        self.assertEqual(JOIN.unit_leg_report_line(meta), f"Report: {self.report}")
        self.assertEqual(JOIN.unit_leg_report_line({**meta, "worker_type": "owner"}), "")
        self.assertEqual(JOIN.unit_leg_report_line({**meta, "workflow_completion": ""}), "")

    def test_a_dead_leg_still_offers_the_same_work_again(self):
        self.jobs.write_text(self.leg_row(self.route, self.path, status="done", note="dead-worker-fail"))
        outcome = {"attempt_id": self.attempt, "classification": "failure"}
        with mock.patch.object(W, "default_parent_session_id", return_value="parent"), \
                mock.patch.object(W, "join_selected_attempts", return_value={"state": "ready", "children": []}), \
                mock.patch.object(W, "_outcome", return_value=outcome):
            result = W.start_work(self.route, self.path, self.jobs, run=lambda *a, **k: self.fail("never launched"))
        self.assertEqual((result["state"], result["required_action"]), ("needs-attention", "compose-again"))


class UnitFinishTest(UnitLegBase):
    def launch_args(self, route, path, **overrides):
        values = dict(capability="unit", dispatch_depth=1, route_file=str(path), route_node="unit",
                      worker_type="review", owner_route_binding=None)
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_the_end_leg_is_sealed_runtime_v1_and_nothing_else_is(self):
        route, path = self.unit_route()
        self.assertEqual(DC.workflow_completion_receipt(self.launch_args(route, path)),
                         ",workflow_completion=runtime-v1")
        for overrides in ({"capability": "autopilot-code"}, {"dispatch_depth": 2}, {"route_node": "other"},
                          {"route_file": None}):
            with self.subTest(overrides=overrides):
                self.assertEqual(DC.workflow_completion_receipt(self.launch_args(route, path, **overrides)), "")
        owner = argparse.Namespace(worker_type="owner", dispatch_depth=1, route_file=str(path),
                                   owner_route_binding=None, capability="autopilot-code", route_node="one-shot")
        self.assertEqual(DC.workflow_completion_receipt(owner), ",workflow_completion=runtime-v1")

    def test_one_mark_says_which_attempt_finishes_its_route(self):
        self.assertTrue(DC.finishes_route({"worker_type": "owner"}))
        self.assertTrue(DC.finishes_route({"worker_type": "review", "workflow_completion": "runtime-v1",
                                           "dispatch_depth": "1"}))
        self.assertFalse(DC.finishes_route({"worker_type": "review", "dispatch_depth": "1"}))
        self.assertFalse(DC.finishes_route({"worker_type": "review", "workflow_completion": "runtime-v1",
                                            "dispatch_depth": "2"}))
        self.assertFalse(DC.finishes_route({"worker_type": "frame", "dispatch_depth": "1"}))

    def test_the_leg_row_names_its_route_and_node_for_the_parent_notice(self):
        route, path = self.unit_route()
        meta = DC.parse_registry_metadata(self.leg_row(route, path, status="done").split("\t")[5].strip())
        self.assertEqual(JOIN.pending_record_identity(meta), (route["route_id"], "unit", JOIN.NO_PARENT_ATTEMPT))

    def test_the_completion_notice_carries_the_sealed_summary_and_points_at_the_report(self):
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text(self.leg_row(route, path, status="done"))
        attempt = W.attempt_id(route, "unit")
        receipt = {"children": [{"attempt_id": attempt, "required_action": "advance-completed"}]}
        before = JOIN.completion_followup_text(receipt, jobs=str(jobs))
        slot = DTC.terminal_slot(Path(route["artifact_root"]), route["route_id"], attempt)
        slot.mkdir(parents=True)
        summary = ("[Completion summary] unit · route " + route["route_id"] + "\nVerdict: issues\n"
                   "Unverified / remaining: one blocking finding\nArtifact: /r/units/unit/report.md")
        (slot / work_intent.SUMMARY_NAME).write_text(summary + "\n")
        self.assertNotIn("Verdict: issues", before)
        # The first line follows the declared language; the sealed summary is carried as written.
        for language, directive in (("en", "no harvest"), ("ko", "harvest는 하지 않습니다")):
            with self.subTest(language=language), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                text = JOIN.completion_followup_text(receipt, jobs=str(jobs))
                self.assertIn("\n" + summary, text)
                self.assertIn(directive, text)
                self.assertNotIn("start --route", text)     # a finished leg asks for no restart

    def test_a_failed_leg_offers_the_route_start_not_a_summary(self):
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text(self.leg_row(route, path, status="done", workflow_completion="runtime-v1"))
        attempt = W.attempt_id(route, "unit")
        text = JOIN.completion_followup_text(
            {"children": [{"attempt_id": attempt, "required_action": "inspect-done-failure"}]}, jobs=str(jobs))
        self.assertNotIn("Verdict", text)
        self.assertIn("No replacement launch", text)
        # A provider refusal: the same handle now runs the review once more without the refused pair.
        jobs.write_text(self.leg_row(route, path, status="done", note="dead-missing-result",
                                     provider_failure_kind="cyberPolicy"))
        refused = JOIN.completion_followup_text(
            {"children": [{"attempt_id": attempt, "required_action": "inspect-done-failure"}]}, jobs=str(jobs))
        self.assertIn("Continue the existing work with its exact handle", refused)
        self.assertIn("runs this review once more on this route without the refused harness and model", refused)
        self.assertIn("pinned to that harness, how to move the pin", refused)
        self.assertNotIn("No replacement launch", refused)
        # The body a notice had before its row recorded the kind is rendered as it was (queue retirement).
        self.assertEqual(JOIN.completion_followup_text(
            {"children": [{"attempt_id": attempt, "required_action": "inspect-done-failure"}]}, jobs=str(jobs),
            include_provider_failure=False), text)

    # The refusal tail wording at 47729d417, and the tail main delivered before d94e5730d changed it.
    _REFUSED_TAIL_NEW = ("The handle runs this review once more on this route without the refused harness "
                         "and model, or its receipt says why not and what to run (for a route pinned to "
                         "that harness, how to move the pin). No manual workflow/cycle finalization is implied.")
    _REFUSED_TAIL_OLD = "No replacement launch or manual workflow/cycle finalization is implied."

    def test_a_refused_leg_body_delivered_before_the_new_tail_stays_a_match_variant(self):
        # Main at 47729d417 delivered "Provider failure ... cyberPolicy." + SAME_PROVIDER_REFUSAL with the
        # old tail. Once the new tail ships, recovery must still match those exact bytes or the queue
        # item and pending record strand and redeliver.
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text(self.leg_row(route, path, status="done", note="dead-missing-result",
                                     provider_failure_kind="cyberPolicy"))
        attempt = W.attempt_id(route, "unit")
        receipt = {"children": [{"attempt_id": attempt, "required_action": "inspect-done-failure"}]}
        current = JOIN.completion_followup_text(receipt, jobs=str(jobs))
        delivered = current.replace(self._REFUSED_TAIL_NEW, self._REFUSED_TAIL_OLD)
        self.assertNotEqual(delivered, current)
        self.assertIn(f"Provider failure for {attempt} was cyberPolicy.", delivered)
        self.assertIn("Retrying with the same harness and model is likely to return the same refusal.",
                      delivered)
        self.assertTrue(delivered.endswith(self._REFUSED_TAIL_OLD), delivered)
        variants = sent_followups(receipt, jobs)
        self.assertEqual(variants[0], current)        # the current body stays first
        self.assertIn(delivered, variants)

    def test_a_refused_leg_beside_a_blocked_owner_keeps_the_delivered_body_as_a_variant(self):
        # A BLOCKED owner sibling must not push the delivered body out of the variants: the old tail
        # variant has to be reachable through the blocked-owner recursion as well.
        route, path = self.unit_route()
        jobs = Path(self.root) / "jobs.log"
        attempt = W.attempt_id(route, "unit")
        # The blocked owner needs its own route file: with the leg's, both rows share one resume
        # command string and the blocked-owner recursion would drop the leg as already covered.
        from route_identity import route_hash, route_id_from_hash
        owner_route = {"work_request": {"text": "owner task", "owner_harness": "codex"}}
        owner_route["route_hash"] = route_hash(owner_route)
        owner_route["route_id"] = route_id_from_hash(owner_route["route_hash"])
        owner_path = Path(self.root) / "owner-route.json"
        owner_path.write_text(json.dumps(owner_route))
        jobs.write_text(
            self.leg_row(route, path, status="done", note="dead-missing-result",
                         provider_failure_kind="cyberPolicy")
            + self.leg_row(route, path, status="done", note="dead-worker-blocked",
                           attempt_id="att-blocked-owner", worker_type="owner",
                           route_file=str(owner_path), route_id=owner_route["route_id"],
                           route_hash=owner_route["route_hash"]))
        receipt = {"children": [
            {"attempt_id": attempt, "required_action": "inspect-done-failure"},
            {"attempt_id": "att-blocked-owner", "required_action": "inspect-done-failure"},
        ]}
        current = JOIN.completion_followup_text(receipt, jobs=str(jobs))
        self.assertIn("ended BLOCKED", current)
        self.assertIn(self._REFUSED_TAIL_NEW, current)
        delivered = current.replace(self._REFUSED_TAIL_NEW, self._REFUSED_TAIL_OLD)
        self.assertNotEqual(delivered, current)
        variants = sent_followups(receipt, jobs)
        self.assertEqual(variants[0], current)
        self.assertIn(delivered, variants)
        self.assertNotIn("Blocker reported by", "\n".join(variants))


class ReviewSectionTest(unittest.TestCase):
    def test_a_review_reports_blocking_findings_are_the_summarys_remaining_items(self):
        report = ("# Review of PR\n\nFinal verdict: issues\n\n## Blocking findings\n\n- A: empty list is ignored\n\n"
                  "## Verification\n\n- Read the diff\n")
        sections = work_intent.report_sections(report)
        self.assertEqual(sections["remaining"], ["A: empty list is ignored"])
        self.assertEqual(sections["verified"], ["Read the diff"])
        korean = "# 검토\n\n최종 판정: 병합 불가\n\n## 병합을 막는 것\n\n- 빈 목록을 무시한다\n"
        self.assertEqual(work_intent.report_sections(korean)["remaining"], ["빈 목록을 무시한다"])
        self.assertEqual(work_intent.report_verdict(korean), "병합 불가")
        clean = "# 검토\n\n최종 판정: 병합 가능\n\n## 병합을 막는 것\n\n없음\n"
        self.assertNotIn("remaining", work_intent.report_sections(clean))   # a none line is no remaining item

    def result(self, text):
        t = work_intent.ui_translator()
        sections = work_intent.report_sections("# Review\n\n" + text)
        return sections, work_intent._result_line({}, t, sections.get("remaining") or [],
                                                  limits=sections.get("limits") or [],
                                                  follow_up=sections.get("follow_up") or [],
                                                  verified=sections.get("verified") or [])

    NONE_ROWS = (   # a review that says it blocks nothing: no "미검증·남은 것: none/없음" line, result "완료"
        "## 막는 지적 없음\n\n막는 문제는 찾지 못했다.\n",
        "## 막는 지적\n\n없음. 막는 문제를 찾지 못했다.\n",
        "## 병합을 막는 것\n\n없음. 확인하지 못한 것은 아래에 따로 적었다.\n",
        "## Blocking\n\n- none (could not reproduce the reported failure)\n",
        "## No blocking issues\n\nThe change is fine.\n",
        "**Blocking**: none\n",
        "## 막는 지적\n\n없음\n",
        "## Blocking\n\n- None.\n",
        "## Blocking: none\n\n- A: this heading says there is none\n",
        "## Blocking findings\n\n| Blocking | none |\n",
    )

    def test_a_review_that_says_it_blocks_nothing_is_not_read_as_failed(self):
        t = work_intent.ui_translator()
        for text in self.NONE_ROWS:
            with self.subTest(text=text):
                sections, result = self.result(text)
                self.assertNotIn("remaining", sections)
                self.assertEqual(result, t("completion.result_done"))

    # When in doubt a finding stays: each of these reads as remaining, and none reads as "완료".
    OPEN_ROWS = (
        # the nine forms the closure check named
        ("## Blocking issues not fixed\n\n- A: the parser drops the last token\n", "A: the parser drops the last token"),
        ("## Blocking — not yet addressed\n\n- A: the parser drops the last token\n", "A: the parser drops the last token"),
        ("## Blockers still open (2 were fixed earlier)\n\n- A: the parser drops the last token\n", "A: the parser drops the last token"),
        ("## Blocking findings (none resolved)\n\n- A: the parser drops the last token\n", "A: the parser drops the last token"),
        ("## 막는 지적 — 수정했다고 했으나 그대로\n\n- 빈 목록을 무시한다\n", "빈 목록을 무시한다"),
        ("## Blocking findings\n\n- None of the callers handle the empty list\n", "None of the callers handle the empty list"),
        ("## Blocking findings\n\n- None-check is missing in parse()\n", "None-check is missing in parse()"),
        ("## Blocking findings\n\n- N/A values crash the importer\n", "N/A values crash the importer"),
        ("## Blocking findings\n\n- None found in parse(); but A: render() breaks on empty input\n",
         "None found in parse(); but A: render() breaks on empty input"),
        ("**Blocking**: None of the callers handle the empty list\n", "None of the callers handle the empty list"),
        ("| Blocking | None of the callers check it |\n", "None of the callers check it"),
        # what the closure check confirmed already stayed open
        ("## Unresolved blockers\n\n- A: bad\n", "A: bad"),
        ("## 해결하지 못한 막는 지적\n\n- A: bad\n", "A: bad"),
        ("## 막는 지적 (고쳐야 함)\n\n- A: bad\n", "A: bad"),
        ("## Blocking findings\n\n- No test covers the failure path\n", "No test covers the failure path"),
        ("## Blocking findings\n\n- 없음을 돌려주는 대신 예외를 던진다\n", "없음을 돌려주는 대신 예외를 던진다"),
        ("## Blocking findings\n\n- Without the lock the counter races\n", "Without the lock the counter races"),
        # a none marker that turns, or one with a sentence of English after it (these two stay in the
        # remaining list; the result line is the general reader's: "완료" for the last)
        ("## Blocking findings\n\n- none, however the cache is stale\n", "none, however the cache is stale"),
        ("## 막는 지적\n\n- 없음. 다만 캐시가 오래됐다.\n", "없음. 다만 캐시가 오래됐다."),
        ("## Blocking findings\n\n- None. The parser drops the last token.\n", "None. The parser drops the last token."),
        # a heading that says none and then turns opens its section
        ("## No blocking issues, but one regression\n\n- A: render() breaks on empty input\n",
         "A: render() breaks on empty input"),
        ("## Zero blockers, however one is open\n\n- A: render() breaks on empty input\n",
         "A: render() breaks on empty input"),
        ("## 막는 지적 없음. 다만 하나는 남았다\n\n- A: 빈 목록에서 죽는다\n", "A: 빈 목록에서 죽는다"),
    )

    def test_a_blocking_finding_is_never_read_as_none(self):
        t = work_intent.ui_translator()
        for text, item in self.OPEN_ROWS:
            with self.subTest(text=text):
                sections, result = self.result(text)
                self.assertEqual(sections.get("remaining"), [item])
                if not text.endswith("The parser drops the last token.\n"):
                    self.assertNotEqual(result, t("completion.result_done"))

    def test_the_first_review_tables_rows_after_the_fix(self):
        t = work_intent.ui_translator()
        done = t("completion.result_done")
        for text in self.NONE_ROWS[:4] + self.NONE_ROWS[4:7]:         # rows 1-4, 6, 7 (7 has two shapes)
            self.assertEqual(self.result(text)[1], done)
        sections, result = self.result("## Blocking issues fixed in this round\n\n- race in Y fixed\n")   # row 5
        self.assertIn(result, {done, done + " — " + t("completion.result_check")})   # either; never a failure
        self.assertNotEqual(result, t("completion.result_with_remaining"))

    def test_a_real_blocking_finding_still_counts_and_the_none_reading_is_this_sections_alone(self):
        sections = work_intent.report_sections("# R\n\n## Blocking findings\n\n- A: bad\n- 없는 파일을 읽는다\n")
        self.assertEqual(sections["remaining"], ["A: bad", "없는 파일을 읽는다"])
        other = work_intent.report_sections("# R\n\n## 남은 것\n\n없음. 다만 하나는 못 했다.\n")
        self.assertEqual(other["remaining"], ["없음. 다만 하나는 못 했다."])            # other headings read as before


class UnitPromptTest(UnitLegBase):
    def adapter(self):
        spec = importlib.util.spec_from_file_location(
            "claude_dispatch_headless_unit", HERE.parent / "adapters/claude/bin/dispatch-headless.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_unit_leg_carries_the_users_work_style_records_before_the_brief(self):
        route, path = self.unit_route()
        self.assertEqual(route["field"], "code")
        adapter = self.adapter()
        args = argparse.Namespace(
            capability="unit", capability_mode="default", worker_mode="qa/code-review", qa="quick",
            intensity="quick", dispatch_depth=1, worker_type="review", attempt_id="att-x", assigned_contract="unit",
            route_node="unit", route_file=str(path), route_id=route["route_id"], owner_route_binding=None,
            model_role="fast reviewer", model_profile="light", resolved_model_settings={}, parent_slug=None,
            parent_session_id=None, capability_owner="unit", owner_harness="claude", worktree=route["cwd"],
            artifact_root=route["artifact_root"], unit="qa/code-review", runtime_dir="", raw_data_dir="",
            parent_attempt_id=None, route_hash=route["route_hash"], launch_head="0" * 40, diff_attribution=None)
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text("")
        env = dict(T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))
        store = Path(self.root) / "ws-store"
        store.mkdir()
        mem = Path(R.ROOT) / "tools" / "memory" / "mem.py"
        env["MEM_STORE"] = str(store)
        with mock.patch.dict(os.environ, env), mock.patch.object(adapter.DISPATCH_MAIN, "dispatch_metadata_prompt",
                                                                 return_value="Dispatch metadata:\n- unit: x\n"):
            def prompt():
                return adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, BRIEF)
            empty = prompt()
            self.assertNotIn("Unit bootstrap material", empty)
            for body, topic in (("WS-UNIT keep comments short.", "unit:qa/code-review"),
                                ("WS-FIELD name the failing command.", "field:code"),
                                ("WS-OTHER another unit's habit.", "unit:dev/backend")):
                subprocess.run([sys.executable, str(mem), "add", "durable", "preference", body, "--scope", "global",
                                "--topic", topic], cwd=route["cwd"], check=True, capture_output=True, env=dict(os.environ))
            carried = prompt()
        self.assertEqual(carried.count("Unit bootstrap material"), 1)
        self.assertLess(carried.index("WS-UNIT"), carried.index("WS-FIELD"))
        self.assertNotIn("WS-OTHER", carried)
        self.assertLess(carried.index("Unit: qa/code-review"), carried.index("Unit bootstrap material"))
        self.assertLess(carried.index("Unit bootstrap material"), carried.index("Assignment:\n" + BRIEF.rstrip()))
        self.assertEqual(carried.replace(carried[carried.index("Unit bootstrap material"):
                                                carried.index("Assignment:\n")], ""), empty)

    def test_the_unit_worker_is_told_no_qa_and_no_intensity_while_the_row_keeps_them(self):
        # 11-20: a unit route has no intensity, so its worker reads `- qa: -` / `- intensity: -` (an Opus review is not
        # handed the word `quick`). The args (and so the row, the environment and the budget) keep `quick`; every other
        # capability's metadata reads as it did.
        route, path = self.unit_route()
        adapter = self.adapter()
        args = argparse.Namespace(
            capability="unit", capability_mode="default", worker_mode="qa/code-review", qa="quick",
            intensity="quick", dispatch_depth=1, worker_type="review", attempt_id="att-x", assigned_contract="unit",
            route_node="unit", route_file=str(path), route_id=route["route_id"], owner_route_binding=None,
            model_role="fast reviewer", model_profile="light", resolved_model_settings={}, parent_slug=None,
            parent_session_id=None, capability_owner="unit", owner_harness="claude", worktree=route["cwd"],
            artifact_root=route["artifact_root"], unit="qa/code-review", runtime_dir="", raw_data_dir="",
            parent_attempt_id=None, route_hash=route["route_hash"], launch_head="0" * 40, diff_attribution=None)
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text("")
        env = dict(T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))
        with mock.patch.dict(os.environ, env):
            prompt = adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, BRIEF)
            metadata = adapter.DISPATCH_MAIN.dispatch_metadata_prompt(adapter._ADAPTER, args)
            staged = adapter.DISPATCH_MAIN.dispatch_metadata_prompt(
                adapter._ADAPTER, argparse.Namespace(**{**vars(args), "capability": "autopilot-code", "intensity": "standard",
                                                        "qa": "standard"}))
        for text in (prompt, metadata):
            self.assertIn("\n- qa: -\n- intensity: -\n", text)
            self.assertNotIn("- qa: quick", text)
            self.assertNotIn("- intensity: quick", text)
        self.assertIn("\n- qa: standard\n- intensity: standard\n", staged)
        self.assertEqual((args.qa, args.intensity), ("quick", "quick"))

    def test_the_first_instruction_is_the_unit_the_brief_and_how_to_end(self):
        route, path = self.unit_route()
        adapter = self.adapter()
        args = argparse.Namespace(
            capability="unit", capability_mode="default", worker_mode="qa/code-review", qa="quick",
            intensity="quick", dispatch_depth=1, worker_type="review", attempt_id="att-x", assigned_contract="unit",
            route_node="unit", route_file=str(path), route_id=route["route_id"], owner_route_binding=None,
            model_role="fast reviewer", model_profile="light", resolved_model_settings={}, parent_slug=None,
            parent_session_id=None, capability_owner="unit", owner_harness="claude", worktree=route["cwd"],
            artifact_root=route["artifact_root"], unit="qa/code-review", runtime_dir="", raw_data_dir="",
            parent_attempt_id=None, route_hash=route["route_hash"], launch_head="0" * 40, diff_attribution=None)
        jobs = Path(self.root) / "jobs.log"
        jobs.write_text("")
        env = dict(T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))   # what the launch binds the leg to
        with mock.patch.dict(os.environ, env), mock.patch.object(adapter.DISPATCH_MAIN, "dispatch_metadata_prompt",
                                                                 return_value="Dispatch metadata:\n- unit: x\n"):
            prompt = adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, BRIEF)
            other = adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, argparse.Namespace(**{**vars(args),
                                                          "capability": "autopilot-code"}), BRIEF)
        self.assertIsNone(other)
        self.assertIn("Unit: qa/code-review", prompt)                         # the unit's own text
        self.assertIn("Review adversarially by default", prompt)             # and its stance
        self.assertIn("Assignment:\n" + BRIEF.rstrip(), prompt)               # the brief, unchanged
        self.assertIn("exactly these three newline-delimited", prompt)         # how to end
        self.assertIn("units/unit/report.md", prompt)                          # where the report goes
        # The kernel's safety lines are in; the kernel document, the owner's rules and the route steps are not.
        for line in ("bounded worker, not the user-facing main session", "Preserve permission, safety and git-state guards",
                     "write only inside the assigned scope", "merge, release, installation, cleanup or UI/status publication",
                     "do not publish task branches or PRs", "retire only your own scratch",
                     "authorize cleanup of user worktrees, native HOME", "Do not implement fixes or widen the review"):
            self.assertIn(line, prompt)
        self.assertIn("`Final verdict: changes requested — head <sha>`", prompt)   # the form the runtime reads
        self.assertLess(prompt.index("Final verdict: changes requested"), prompt.index("For the terminal final response"))
        import worker_bootstrap as wb
        self.assertIn("where there is no git repository, leave out ` — head <sha>`", prompt)
        self.assertEqual(wb.unit_verdict_prompt("support"), "")      # only a review's judgment is read
        self.assertNotIn("dispatch another worker", prompt)     # a later route lets a worker call this one
        for owner_only in ("Portable Worker Kernel", "Worker Type", "supervised owner", "owner-execution",
                           "Route steps", "runtime_wait"):
            self.assertNotIn(owner_only, prompt)
        import worker_bootstrap
        self.assertLess(len(worker_bootstrap.unit_safety_prompt("review").encode()), 2048)
        self.assertLess(len(prompt), 15_400)   # the unit's own text grew on main; the first instruction stays one short block

    def test_a_lookup_leg_is_not_told_how_to_start_another_worker_and_other_legs_are_unchanged(self):
        # `general/explore` says "no further workers" and `roles/worker-types/support.md` says a support worker
        # dispatches none, so its first instruction omits the paragraph that teaches a unit worker how; the
        # others' instruction keeps it exactly where it was (right after the safety lines).
        import worker_bootstrap as wb
        call = wb.unit_call_prompt(R.ROOT) + "\n"
        prompts = {}
        for unit, worker_type, role in (("general/explore", "support", "fast tool worker"),
                                        ("qa/code-review", "review", "fast reviewer")):
            route, path = self.unit_route(unit=unit)
            adapter = self.adapter()
            args = argparse.Namespace(
                capability="unit", capability_mode="default", worker_mode=unit, qa="quick",
                intensity="quick", dispatch_depth=1, worker_type=worker_type, attempt_id="att-x",
                assigned_contract="unit", route_node="unit", route_file=str(path), route_id=route["route_id"],
                owner_route_binding=None, model_role=role, model_profile="light", resolved_model_settings={},
                parent_slug=None, parent_session_id=None, capability_owner="unit", owner_harness="claude",
                worktree=route["cwd"], artifact_root=route["artifact_root"], unit=unit, runtime_dir="",
                raw_data_dir="", parent_attempt_id=None, route_hash=route["route_hash"], launch_head="0" * 40,
                diff_attribution=None)
            jobs = Path(self.root) / "jobs.log"
            jobs.write_text("")
            env = dict(T.P.prepare_route_artifact_env(path, start=True, jobs=jobs))
            with mock.patch.dict(os.environ, env), mock.patch.object(
                    adapter.DISPATCH_MAIN, "dispatch_metadata_prompt", return_value="Dispatch metadata:\n- unit: x\n"):
                prompts[unit] = adapter.DISPATCH_MAIN.unit_leg_prompt(adapter._ADAPTER, args, BRIEF)
        self.assertNotIn("Starting another worker", prompts["general/explore"])
        self.assertNotIn("--ephemeral", prompts["general/explore"])
        self.assertIn("No further workers", prompts["general/explore"])
        self.assertIn(wb.unit_safety_prompt("review") + call, prompts["qa/code-review"])


if __name__ == "__main__":
    unittest.main()
