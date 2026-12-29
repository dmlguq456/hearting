#!/usr/bin/env python3
"""A usage-limit pause with a known reset time, or an owner launch that did not start,
resumes itself once and tells its session."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from itertools import product
import errno
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import capacity_auto_resume as C  # noqa: E402

PAUSE = {"state": "waiting-capacity", "reason": "owner-capacity-wait", "required_action": "resume-after-capacity",
         "route_id": "rt-0123456789abcdef", "retry_at": "2026-10-07T12:00:00Z"}
RETRY_EPOCH = C._epoch(PAUSE["retry_at"])


class ArmTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.jobs = self.root / "jobs.log"
        self.route = self.root / "route.json"
        self.spawned = []

    def arm(self, result=PAUSE, env=None, *, spawn=None):
        return C.arm(result, self.route, self.jobs, environ=env or {}, now=lambda: RETRY_EPOCH - 3600,
                     spawn=spawn or (lambda argv, **kw: self.spawned.append((argv, kw["env"]))))

    def test_one_resume_per_route_and_reset_time(self):
        armed = self.arm()
        self.assertEqual((armed["state"], armed["resume_at"]), ("armed", PAUSE["retry_at"]))
        self.assertEqual(self.arm()["state"], "already-armed")
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.spawned[0][1][C.CHAIN_ENV], "1")
        record = json.loads(Path(armed["record"]).read_text())
        self.assertEqual((record["state"], record["route_file"]), ("armed", str(self.route.resolve())))

    def test_failed_spawn_releases_the_exact_record_for_one_retry(self):
        refused = mock.Mock(side_effect=BlockingIOError(errno.EAGAIN, "fixture spawn"))
        path = C.record_path(self.jobs, PAUSE["route_id"], PAUSE["retry_at"])
        with self.assertRaises(BlockingIOError):
            self.arm(spawn=refused)
        refused.assert_called_once()
        self.assertFalse(path.exists())
        self.assertEqual(self.arm()["record"], str(path))
        self.assertEqual(self.arm()["state"], "already-armed")
        self.assertEqual(len(self.spawned), 1)

    def test_interruption_after_spawn_keeps_the_existing_owner(self):
        def spawn(argv, **kwargs):
            self.assertEqual(self.arm()["state"], "already-armed")
            self.spawned.append((argv, kwargs["env"]))

        with mock.patch.object(C, "end_with_test", side_effect=OSError("fixture post-spawn")):
            with self.assertRaisesRegex(OSError, "fixture post-spawn"):
                self.arm(spawn=spawn)
        self.assertEqual(self.arm()["state"], "already-armed")
        self.assertEqual(len(self.spawned), 1)

    def test_unit_carrier_arms_only_for_the_parent_and_only_once(self):
        source = "att-unit"
        offer = {"reason": C.UNIT_CAPACITY_PAUSE, "route_id": PAUSE["route_id"], "source_attempt_id": source}
        pending = {"route_id": offer["route_id"], "route_file": str(self.route),
                   "route_hash": "sha256:sealed", "source_attempt_id": source, "source": {"parent_sid": "parent"}}
        with mock.patch("dispatch_replacement.unit_capacity_pause", return_value=pending), \
                mock.patch("session_identity.identity", return_value=SimpleNamespace(known=True, session_id="parent")), \
                mock.patch("route_authority.owns", return_value=False) as owns:
            self.assertIsNone(self.arm(offer))
            owns.return_value = True
            armed = self.arm(offer)
            self.assertEqual(self.arm(offer)["state"], "already-armed")
        self.assertEqual(len(self.spawned), 1)
        path = Path(armed["record"])
        self.assertEqual(json.loads(path.read_text())["unit_route_hash"], pending["route_hash"])
        with mock.patch("dispatch_replacement.unit_capacity_pause", return_value=None):
            C.run(path, now=lambda: RETRY_EPOCH, call=mock.Mock(side_effect=AssertionError("unit already settled")),
                  follow=lambda _: None)
        self.assertEqual(json.loads(path.read_text())["notice"], "skipped-unit-no-longer-pending")

    def test_armed_record_without_a_runner_does_not_hold_retirement(self):
        # An armed record whose runner never started (the caller died between
        # writing it and spawning, or the spawn failed in an older release)
        # must not hold retirement forever; an unconfirmable runner still does.
        route = {"route_id": PAUSE["route_id"], "route_hash": "sha256:sealed", "capability": "unit"}
        closed = {"terminal_gate_proven": False, "autoclose": {"reason": "fixture"}}
        armed = self.arm()
        self.assertEqual(armed["state"], "armed")
        self.assertFalse(C.pending_capacity_resume(self.jobs, self.route, route, closed))
        with mock.patch.object(C, "_record_runner_alive", return_value=None):
            self.assertTrue(C.pending_capacity_resume(self.jobs, self.route, route, closed))

    def test_armed_record_with_a_live_runner_still_holds_retirement(self):
        import subprocess

        route = {"route_id": PAUSE["route_id"], "route_hash": "sha256:sealed", "capability": "unit"}
        closed = {"terminal_gate_proven": False, "autoclose": {"reason": "fixture"}}
        retry_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        path = C.record_path(self.jobs, PAUSE["route_id"], retry_at)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"schema": "capacity-resume-v1", "route_id": PAUSE["route_id"],
             "route_file": str(self.route.resolve()), "jobs": str(self.jobs),
             "retry_at": retry_at, "chain": 1, "state": "armed", "cause": "capacity",
             "harness": "", "source_attempt_id": "", "usage_state": "",
             "armed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
        proc = subprocess.Popen([sys.executable, str(HERE / "capacity_auto_resume.py"),
                                 "run", "--record", str(path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if C._record_runner_alive(path):
                    break
                time.sleep(0.05)
            self.assertTrue(C._record_runner_alive(path))
            self.assertTrue(C.pending_capacity_resume(self.jobs, self.route, route, closed))
        finally:
            proc.kill()
            proc.wait(timeout=10)

    def test_retirement_uses_the_same_pending_unit_check_as_the_timer(self):
        source = "att-unit"
        offer = {**PAUSE, "reason": C.UNIT_CAPACITY_PAUSE, "source_attempt_id": source}
        pending = {"route_id": offer["route_id"], "route_file": str(self.route),
                   "route_hash": "sha256:sealed", "source_attempt_id": source, "source": {"parent_sid": "parent"}}
        route = {"route_id": offer["route_id"], "route_hash": pending["route_hash"], "capability": "unit"}
        closed = {"terminal_gate_proven": False, "autoclose": {"reason": "fixture"}}
        with mock.patch("dispatch_replacement.unit_capacity_pause", return_value=pending) as eligible, \
                mock.patch("session_identity.identity", return_value=SimpleNamespace(known=True, session_id="parent")), \
                mock.patch("route_authority.owns", return_value=True):
            armed = self.arm(offer)
            with mock.patch.object(C, "_record_runner_alive", return_value=True):
                self.assertTrue(C.pending_capacity_resume(self.jobs, self.route, route, closed))
            eligible.return_value = None
            self.assertFalse(C.pending_capacity_resume(self.jobs, self.route, route, closed))
            C.run(Path(armed["record"]), now=lambda: RETRY_EPOCH + C.SLACK_SECONDS,
                  call=mock.Mock(side_effect=AssertionError("unit no longer pending")), follow=lambda _: None)
            self.assertEqual(json.loads(Path(armed["record"]).read_text())["notice"],
                             "skipped-unit-no-longer-pending")

    def test_the_record_names_the_paused_harness_attempt_and_usage_state(self):
        armed = self.arm({**PAUSE, "harness": "claude", "source_attempt_id": "att-dead",
                          "usage_state": "allocation-usage-gate"})
        record = json.loads(Path(armed["record"]).read_text())
        self.assertEqual((record["harness"], record["source_attempt_id"], record["usage_state"]),
                         ("claude", "att-dead", "allocation-usage-gate"))

    def test_what_arms_nothing(self):
        for result in ({**PAUSE, "reason": "launch-capacity-wait"}, {**PAUSE, "state": "running"}):
            with self.subTest(result=result):
                self.assertIsNone(self.arm(result))
        self.assertEqual(self.spawned, [])

    CAP = RETRY_EPOCH - 3600 + C.MAX_SLEEP_SECONDS - C.SLACK_SECONDS

    def test_unknown_reset_and_far_reset_arm_a_capacity_wait_to_the_cap(self):
        paused = {**PAUSE, "source_attempt_id": "att-dead", "harness": "claude"}
        for retry_at in (None, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(RETRY_EPOCH + 8 * 24 * 3600))):
            with self.subTest(retry_at=retry_at):
                self.spawned.clear()
                armed = self.arm({**paused, "retry_at": retry_at, "route_id": f"rt-{retry_at is None}"})
                self.assertEqual((armed["state"], armed["cause"]), ("armed", "capacity"))
                self.assertEqual(C._epoch(armed["resume_at"]), self.CAP)
                record = json.loads(Path(armed["record"]).read_text())
                self.assertEqual((record["cause"], record["retry_at"]), ("capacity", armed["resume_at"]))
                self.assertEqual(len(self.spawned), 1)
                again = self.arm({**paused, "retry_at": retry_at, "route_id": f"rt-{retry_at is None}"})
                self.assertEqual(again["state"], "already-armed")   # one wait per route and source attempt
                self.assertEqual(len(self.spawned), 1)

    def test_chain_limit_keeps_a_known_reset(self):
        # Past the chain limit a known reset is still a time to wait for, not a reason
        # to fall back to the longest wait.
        armed = self.arm({**PAUSE, "source_attempt_id": "att-dead"}, env={C.CHAIN_ENV: str(C.MAX_CHAIN + 1)})
        self.assertEqual((armed["state"], armed["cause"], armed["resume_at"]),
                         ("armed", "capacity", PAUSE["retry_at"]))
        self.assertEqual(json.loads(Path(armed["record"]).read_text())["chain"], C.MAX_CHAIN + 2)

    def test_a_past_reset_past_the_chain_limit_waits_at_least_the_floor(self):
        # A stale reader value (the reset already passed) must not re-arm in the same
        # second after the limit: the floor doubles per step past it.
        now = RETRY_EPOCH - 3600
        past = {**PAUSE, "retry_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)),
                "source_attempt_id": "att-dead"}
        for cause, result in (
                ("capacity", past),
                ("launch-capacity", {**past, "reason": "launch-capacity-wait",
                                     "required_action": "report-capacity-wait"})):
            for chain, floor in ((C.MAX_CHAIN, C.LATER_SECONDS), (C.MAX_CHAIN + 1, 2 * C.LATER_SECONDS)):
                with self.subTest(cause=cause, chain=chain):
                    self.spawned.clear()
                    armed = self.arm({**result, "route_id": f"rt-{cause}-{chain}"},
                                     env={C.CHAIN_ENV: str(chain)})
                    self.assertEqual((armed["state"], armed["cause"]), ("armed", cause))
                    self.assertGreaterEqual(C._epoch(armed["resume_at"]), now + floor)
        # A huge recorded chain neither computes a huge power nor passes the longest wait.
        self.spawned.clear()
        armed = self.arm({**past, "route_id": "rt-huge-chain"}, env={C.CHAIN_ENV: str(10 ** 9)})
        self.assertLessEqual(C._epoch(armed["resume_at"]),
                             now + C.MAX_SLEEP_SECONDS - C.SLACK_SECONDS)

    def test_only_a_capacity_pause_waits_to_the_cap(self):
        """keep-human-exits ② is out of this rule: `launch-not-started` keeps its
        no-arm exit at the chain limit; a `launch-capacity` pause without a reset
        time never occurs and stays unarmed."""
        launch = {"state": "waiting-capacity", "reason": "launch-capacity-wait",
                  "required_action": "report-capacity-wait", "route_id": "rt-b", "retry_at": None}
        self.assertIsNone(self.arm(launch))
        self.assertIsNone(self.arm({"state": "needs-attention", "reason": "owner-launch-not-started",
                                    "required_action": "resume-later", "route_id": "rt-y"},
                                   env={C.CHAIN_ENV: str(C.MAX_CHAIN)}))


    def test_a_launch_that_did_not_start_is_run_again_a_minute_later(self):
        """keep-human-exits ②: three launches in a row that did not start are reported
        as a start failure, so this exit keeps its no-arm rule at the chain limit."""
        for index, reason in enumerate(C.LATER_REASONS):
            with self.subTest(reason=reason):
                result = {"state": "needs-attention", "reason": reason, "required_action": "resume-later",
                          "route_id": f"rt-{index}"}
                armed = self.arm(result)
                self.assertEqual((armed["state"], armed["cause"]), ("armed", "launch-not-started"))
                self.assertEqual(C._epoch(armed["resume_at"]), RETRY_EPOCH - 3600 + C.LATER_SECONDS)
                self.assertEqual(json.loads(Path(armed["record"]).read_text())["cause"], "launch-not-started")
        # The same reason without the resume-later remedy is a diagnostic, not a pause.
        self.assertIsNone(self.arm({"state": "needs-attention", "reason": "owner-launch-not-admitted",
                                    "route_id": "rt-x"}))
        self.assertIsNone(self.arm({"state": "needs-attention", "reason": "owner-launch-not-started",
                                    "required_action": "resume-later", "route_id": "rt-y"},
                                   env={C.CHAIN_ENV: str(C.MAX_CHAIN)}))

    def test_a_full_start_budget_after_the_bounded_wait_resumes_at_its_retry_time(self):
        refused = {"state": "waiting-capacity", "reason": "launch-capacity-wait",
                   "required_action": "report-capacity-wait", "route_id": "rt-budget",
                   "retry_at": PAUSE["retry_at"]}
        armed = self.arm(refused)
        self.assertEqual((armed["state"], armed["cause"], armed["resume_at"]),
                         ("armed", "launch-capacity", PAUSE["retry_at"]))
        # The first refusal is the parent's bounded wait; inside an automatic resume nobody waits.
        first = {**refused, "route_id": "rt-first", "required_action": "resume-after-capacity"}
        self.assertIsNone(self.arm(first))
        self.assertEqual(self.arm(first, env={C.CHAIN_ENV: "1"})["cause"], "launch-capacity")
        last = self.arm({**refused, "route_id": "rt-last"}, env={C.CHAIN_ENV: str(C.MAX_CHAIN)})
        self.assertEqual((last["state"], last["cause"], last["resume_at"]),
                         ("armed", "launch-capacity", PAUSE["retry_at"]))
        self.assertIsNone(self.arm({**refused, "route_id": "rt-none", "retry_at": None}))
        self.assertEqual(len(self.spawned), 3)

    def test_a_launch_capacity_wait_frees_its_name_after_run(self):
        # A stable capped-wait key must be freed after its one resume, or the next
        # pause of the same source is refused as `already-armed`. The `capacity`
        # subTest keeps the pre-existing behavior.
        for cause, reason, action in (
                ("capacity", "owner-capacity-wait", "resume-after-capacity"),
                ("launch-capacity", "launch-capacity-wait", "report-capacity-wait")):
            with self.subTest(cause=cause):
                route_id, source = f"rt-{cause}-name", f"att-{cause}"
                path = C.record_path(self.jobs, route_id, "capacity-wait:" + source)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"state": "armed", "cause": cause, "route_id": route_id,
                                            "retry_at": "1970-01-01T00:16:40Z", "route_file": str(self.route),
                                            "jobs": str(self.jobs), "chain": C.MAX_CHAIN + 1}))
                clock, calls = [1000.0], []
                def sleep(seconds):
                    clock[0] += seconds
                with mock.patch.object(C, "_notify"):
                    C.run(path, sleep=sleep, now=lambda: clock[0],
                          call=lambda argv, **kw: calls.append(argv)
                          or SimpleNamespace(returncode=0, stdout='{"state":"running"}\n'))
                self.assertEqual(len(calls), 1)
                self.assertFalse(path.exists())   # the stable name is free again
                self.assertEqual(len(list(path.parent.glob(path.stem + ".resumed-*.json"))), 1)
                again = self.arm({"state": "waiting-capacity", "reason": reason,
                                  "required_action": action, "route_id": route_id,
                                  "retry_at": PAUSE["retry_at"], "source_attempt_id": source},
                                 env={C.CHAIN_ENV: str(C.MAX_CHAIN)})
                self.assertEqual((again["state"], again["cause"]), ("armed", cause))

    def test_an_answer_awaiting_the_parent_is_started_at_once(self):
        armed = self.arm({"reason": C.ANSWER_REASON, "route_id": "rt-answer"})
        self.assertEqual((armed["state"], armed["cause"]), ("armed", "answer"))
        self.assertEqual(C._epoch(armed["resume_at"]), RETRY_EPOCH - 3600)
        self.assertEqual(len(self.spawned), 1)

    def test_replacement_resume_identity_is_time_independent_and_exact_per_source(self):
        eligible = {"route_id": "rt-replacement", "route_hash": "sha256:route",
                    "source_attempt_id": "att-source", "route_file": str(self.route.resolve())}
        result = {"reason": C.NO_PROGRESS_REASON, "route_id": eligible["route_id"],
                  "source_attempt_id": eligible["source_attempt_id"]}
        starts = []
        with mock.patch("dispatch_replacement.parent_resume_eligibility",
                        side_effect=lambda _jobs, source, **_kw: {**eligible,
                            "source_attempt_id": source}):
            first = C.arm(result, self.route, self.jobs, environ={},
                          spawn=lambda argv, **kw: starts.append(argv), now=lambda: RETRY_EPOCH - 3600)
            later = C.arm(result, self.route, self.jobs, environ={},
                          spawn=lambda argv, **kw: starts.append(argv), now=lambda: RETRY_EPOCH + 60)
            other = C.arm({**result, "source_attempt_id": "att-other"}, self.route, self.jobs, environ={},
                          spawn=lambda argv, **kw: starts.append(argv), now=lambda: RETRY_EPOCH + 120)
        self.assertEqual(first["record"], later["record"])
        self.assertEqual(later["state"], "already-armed")
        self.assertNotEqual(first["record"], other["record"])
        self.assertEqual((len(starts), other["state"]), (2, "armed"))
        saved = json.loads(Path(first["record"]).read_text())
        self.assertEqual((saved["cause"], saved["source_attempt_id"], saved["retry_at"]),
                         ("replacement", "att-source", time.strftime(
                             "%Y-%m-%dT%H:%M:%SZ", time.gmtime(RETRY_EPOCH - 3600))))
        self.assertIsNone(C.arm({**result, "source_attempt_id": "att-generic"}, self.route,
                                self.jobs, environ={}, spawn=lambda *a, **k: self.fail("generic notice armed"),
                                now=lambda: RETRY_EPOCH))

    def test_replacement_uses_route_time_as_deadline_but_not_as_record_identity(self):
        path = C.replacement_record_path(self.jobs, "rt-replacement", "sha256:route", "att-source")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"state": "armed", "cause": "replacement",
                                    "route_id": "rt-replacement", "retry_at": "1970-01-01T00:16:40Z",
                                    "route_file": str(self.route), "jobs": str(self.jobs)}))
        calls = []
        clock = [1000.0]
        with mock.patch.object(C, "_notify") as notify:
            C.run(path, sleep=lambda seconds: self.fail("replacement resume was delayed"),
                  now=lambda: clock[0], call=lambda argv, **kw: calls.append(argv) or
                  SimpleNamespace(returncode=0, stdout='{"state":"running","owner_attempt_id":"att-next"}\n'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2:4], ["start", "--route"])
        self.assertEqual(json.loads(path.read_text())["cause"], "replacement")
        notify.assert_called_once()
        eligible = {"route_id": "rt-replacement", "route_hash": "sha256:route",
                    "source_attempt_id": "att-source", "route_file": str(self.route.resolve())}
        with mock.patch("dispatch_replacement.parent_resume_eligibility", return_value=eligible):
            replay = C.arm({"reason": C.NO_PROGRESS_REASON, "route_id": "rt-replacement",
                            "source_attempt_id": "att-source"}, self.route, self.jobs, environ={},
                           spawn=lambda *a, **k: self.fail("resumed edge spawned again"), now=lambda: 5000)
        self.assertEqual((replay["record"], replay["state"]), (str(path), "already-armed"))


class RunTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # The record sits where `arm` puts a reset-timed wait: reset-time key, not a fixed capped-wait key.
        self.path = C.record_path(Path(self._tmp.name) / "jobs.log", PAUSE["route_id"], PAUSE["retry_at"])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"state": "armed", "route_id": PAUSE["route_id"], "retry_at": PAUSE["retry_at"],
                                         "route_file": "/r/route.json", "jobs": str(Path(self._tmp.name) / "jobs.log")}))
        self.clock = [RETRY_EPOCH - 120]

    def sleep(self, seconds):
        self.clock[0] += seconds

    def test_it_waits_past_the_reset_runs_start_once_and_records_it(self):
        calls = []
        receipt = {"state": "running", "owner_attempt_id": "att-1"}
        done = SimpleNamespace(returncode=0, stdout=json.dumps(receipt) + "\n")
        with mock.patch.object(C, "_notify") as notify:
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0],
                  call=lambda argv, **kw: calls.append(argv) or done)
        self.assertGreaterEqual(self.clock[0], RETRY_EPOCH + C.SLACK_SECONDS)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2:5], ["start", "--route", "/r/route.json"])
        self.assertTrue(calls[0][1].endswith("/utilities/capability-route.py"))
        record = json.loads(self.path.read_text())
        self.assertEqual((record["state"], record["owner_attempt_id"]), ("resumed", "att-1"))
        notify.assert_called_once()
        self.assertEqual(C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0],
                               call=lambda *a, **k: self.fail("resumed twice")), 0)

    def test_a_closed_route_is_started_and_only_a_plain_completed_skips_the_notice(self):
        # Four of five Codex waits armed on 10-29 named routes that were
        # continued and closed by other paths. `start` still runs (it retries
        # settlement and spec publication and reports what is left); only a
        # plain `completed` of a proven finished route sends no notice.
        route = Path(self._tmp.name) / "routes" / "rt-closed.json"
        route.parent.mkdir()
        route.write_text(json.dumps({"route_id": PAUSE["route_id"], "route_hash": "sha256:route"}))
        record = json.loads(self.path.read_text())
        outcome = route.with_name("rt-closed.outcome.json")
        proven = {"route_id": PAUSE["route_id"], "route_hash": "sha256:route",
                  "terminal_gate_proven": True}
        completed = {"state": "completed", "required_action": "advance-completed"}
        pending = {"state": "needs-attention", "reason": "workflow-completion-pending"}
        cases = (
            (proven, completed, False),
            (proven, pending, True),                                  # settlement left: say so
            (proven, {**completed, "next_leg": {"index": 1}}, True),  # the plan goes on
            ({**proven, "terminal_gate_proven": False}, completed, True),
            ({**proven, "autoclose": True}, completed, True),
            ({**proven, "route_id": "rt-other"}, completed, True),
        )
        for closure, receipt, notified in cases:
            with self.subTest(closure=closure, receipt=receipt):
                self.path.write_text(json.dumps({**record, "route_file": str(route)}))
                outcome.write_text(json.dumps(closure))
                calls = []
                done = SimpleNamespace(returncode=0, stdout=json.dumps(receipt) + "\n")
                with mock.patch.object(C, "_notify") as notify:
                    C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0],
                          call=lambda argv, **kw: calls.append(argv) or done)
                self.assertEqual(len(calls), 1)
                self.assertEqual(notify.call_count, 1 if notified else 0)
                saved = json.loads(self.path.read_text())
                self.assertEqual((saved["state"], saved["result_state"]), ("resumed", receipt["state"]))
                self.assertEqual(saved.get("notice"), None if notified else "skipped-route-completed")
        # A framed route's closure is never treated as plainly finished.
        self.path.write_text(json.dumps({**record, "route_file": str(route)}))
        outcome.write_text(json.dumps(proven))
        done = SimpleNamespace(returncode=0, stdout=json.dumps(completed) + "\n")
        with mock.patch("route_plan.is_framed_route", return_value=True), \
                mock.patch.object(C, "_notify") as notify:
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0], call=lambda argv, **kw: done)
        notify.assert_called_once()

    def test_unit_resume_hands_off_the_exact_successors_completion(self):
        record = {**json.loads(self.path.read_text()), "unit_route_hash": "sha256:unit",
                  "source_attempt_id": "att-limited"}
        self.path.write_text(json.dumps(record))
        receipt = {"state": "completed", "unit_attempt_id": "att-resumed",
                   "continues_attempt_id": "att-limited", "summary": "the sealed review"}
        done = SimpleNamespace(returncode=0, stdout=json.dumps(receipt) + "\n")
        pending = {"route_file": record["route_file"], "route_hash": record["unit_route_hash"]}
        row = SimpleNamespace(metadata={"route_hash": record["unit_route_hash"],
                                        "replacement_original_attempt_id": "att-limited",
                                        "parent_sid": "unit-parent",
                                        "parent_completion_delivery": "claude-parent-runtime"})
        for state in ("running", "completed"):
            for ack in (None, "acked"):
                with self.subTest(state=state, ack=ack), \
                        mock.patch("dispatch_replacement.unit_capacity_pause", return_value=pending), \
                        mock.patch("dispatch_completion_join.exact_attempt_row", return_value=row), \
                        mock.patch("peer_obligations._registered_terminal_state", return_value=ack), \
                        mock.patch("peer_obligations.retain_registered_completion", return_value=True) as retain, \
                        mock.patch.object(C, "_route_finished", return_value=True), \
                        mock.patch.object(C, "_notify") as notify:
                    self.path.write_text(json.dumps(record))
                    current = {**receipt, "state": state}
                    done.stdout = json.dumps(current) + "\n"
                    C.run(self.path, now=lambda: RETRY_EPOCH + C.SLACK_SECONDS, call=lambda *args, **kw: done)
                    if state == "running":
                        retain.assert_called_once_with(
                            Path(record["jobs"]), "att-resumed", "unit-parent", "claude-parent-runtime")
                    else:
                        retain.assert_not_called()
                    self.assertEqual(notify.call_count, int(state == "running" or ack is None))

    def test_the_resume_runs_the_installed_release_not_the_arming_one(self):
        done = SimpleNamespace(returncode=0, stdout="{}\n")
        calls = []
        with mock.patch("parent_next_directive.command_home", return_value="/data/hearting/current"), \
             mock.patch.object(C, "_notify"):
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0],
                  call=lambda argv, **kw: calls.append(argv) or done)
        self.assertEqual(calls[0][1], "/data/hearting/current/utilities/capability-route.py")

    def test_an_answer_record_runs_start_without_the_reset_slack(self):
        record = json.loads(self.path.read_text())
        self.path.write_text(json.dumps({**record, "cause": "answer", "retry_at": PAUSE["retry_at"]}))
        self.clock[0] = RETRY_EPOCH
        calls = []
        done = SimpleNamespace(returncode=0, stdout=json.dumps({"state": "running", "owner_attempt_id": "att-2"}) + "\n")
        with mock.patch.object(C, "_notify") as notify:
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0],
                  call=lambda argv, **kw: calls.append(argv) or done)
        self.assertEqual(self.clock[0], RETRY_EPOCH)  # no wait
        self.assertEqual(calls[0][2:5], ["start", "--route", "/r/route.json"])
        self.assertEqual(json.loads(self.path.read_text())["owner_attempt_id"], "att-2")
        notify.assert_called_once()

    def claude_pause(self, **extra):
        record = json.loads(self.path.read_text())
        self.path.write_text(json.dumps({**record, "cause": "capacity", "harness": "claude",
                                         "source_attempt_id": "att-dead", "usage_state": "2026-10-07T12:00:00Z",
                                         **extra}))

    def test_a_claude_pause_resumes_once_the_recheck_clears_it_and_can_pause_again(self):
        self.claude_pause()
        self.clock[0] = RETRY_EPOCH - 7200
        checks, calls, nested = [], [], []
        def cleared(rec):
            checks.append(self.clock[0])
            return len(checks) == 2
        def call(argv, **kw):
            calls.append(argv)
            # The resumed start pauses again with the same reset: it must arm a fresh record.
            nested.append(C.arm({**PAUSE, "harness": "claude"}, "/r/route.json", Path(self._tmp.name) / "jobs.log",
                                environ={}, now=lambda: self.clock[0], spawn=lambda argv, **kw: None))
            return SimpleNamespace(returncode=0, stdout=json.dumps({"state": "waiting-capacity",
                                                                     "retry_at": PAUSE["retry_at"]}) + "\n")
        record_path = C.record_path(Path(self._tmp.name) / "jobs.log", PAUSE["route_id"], PAUSE["retry_at"])
        record_path.parent.mkdir(parents=True, exist_ok=True)
        self.path.replace(record_path)
        self.path = record_path
        with mock.patch.object(C, "_notify") as notify:
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0], call=call, cleared=cleared)
        self.assertEqual(checks[1] - checks[0], C.RECHECK_SECONDS)
        self.assertLess(self.clock[0], RETRY_EPOCH)
        self.assertEqual(calls[0][2:5], ["start", "--route", "/r/route.json"])
        self.assertEqual(nested[0]["state"], "armed")
        [moved] = self.path.parent.glob(self.path.stem + ".early-*.json")
        early = json.loads(moved.read_text())
        self.assertEqual((early["state"], early["early"]), ("resumed", True))
        self.assertEqual(json.loads(self.path.read_text())["state"], "armed")  # the new pause's own record
        notify.assert_called_once()

    def test_a_followed_wait_keeps_its_recheck_schedule(self):
        # RV-1027#2: a release follow starts `run` again on the same record; the
        # usage recheck keeps its arm-time schedule instead of waiting 10 more minutes.
        self.clock[0] = RETRY_EPOCH - 7200
        armed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                 time.gmtime(self.clock[0] - C.RECHECK_SECONDS + 30))
        self.claude_pause(armed_at=armed_at)
        start, checks = self.clock[0], []
        done = SimpleNamespace(returncode=0, stdout="{}\n")
        with mock.patch.object(C, "_notify"):
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0], call=lambda argv, **kw: done,
                  cleared=lambda rec: checks.append(self.clock[0]) or True)
        self.assertLess(checks[0] - start, C.RECHECK_SECONDS)

    def test_a_pause_the_recheck_never_clears_waits_for_its_reset(self):
        self.claude_pause()
        self.clock[0] = RETRY_EPOCH - 3000
        checks = []
        done = SimpleNamespace(returncode=0, stdout="{}\n")
        with mock.patch.object(C, "_notify"):
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0], call=lambda argv, **kw: done,
                  cleared=lambda rec: checks.append(self.clock[0]) and False)
        self.assertEqual(len(checks), 3000 // C.RECHECK_SECONDS)
        self.assertGreaterEqual(self.clock[0], RETRY_EPOCH + C.SLACK_SECONDS)
        self.assertNotIn("early", json.loads(self.path.read_text()))

    def test_only_a_claude_usage_limit_is_rechecked_and_only_ok_clears_it(self):
        import dispatch_capacity_evidence as Q
        record = {"cause": "capacity", "harness": "claude", "jobs": "/j/jobs.log", "source_attempt_id": "att-dead",
                  "usage_state": "2026-10-07T12:00:00Z"}
        with mock.patch.object(Q, "attempt_model", return_value="claude-opus-4-6") as model, \
             mock.patch.object(Q, "usage_states", return_value={"claude": "ok"}) as states:
            self.assertTrue(C._cleared(record))
        model.assert_called_once_with("/j/jobs.log", "att-dead")
        states.assert_called_once_with("/j/jobs.log", models={"claude": "claude-opus-4-6"}, recheck=True)
        for state in ("limited(2026-10-07T12:00:00Z)", "unknown"):
            with mock.patch.object(Q, "attempt_model", return_value="claude-opus-4-6"), \
                 mock.patch.object(Q, "usage_states", return_value={"claude": state}):
                self.assertFalse(C._cleared(record))
        with mock.patch.object(Q, "usage_states", side_effect=AssertionError("asked")):
            for other in ({**record, "cause": "answer"}, {**record, "harness": ""},
                          {**record, "usage_state": "allocation-usage-gate"}):
                self.assertFalse(C._cleared(other))

    def test_cleared_reads_record_harness(self):
        import dispatch_capacity_evidence as Q
        record = {"cause": "capacity", "harness": "codex", "jobs": "/j/jobs.log", "source_attempt_id": "att-dead",
                  "usage_state": "2026-10-07T12:00:00Z"}
        with mock.patch.object(Q, "attempt_model", return_value="gpt-x"), \
             mock.patch.object(Q, "usage_states", return_value={"codex": "ok"}) as states:
            self.assertTrue(C._cleared(record))
        states.assert_called_once_with("/j/jobs.log", models={"codex": "gpt-x"}, recheck=True)
        with mock.patch.object(Q, "attempt_model", return_value="gpt-x"), \
             mock.patch.object(Q, "usage_states", return_value={}):   # a reader that cannot say `ok`
            self.assertFalse(C._cleared(record))

    def test_cap_wait_resumes_through_the_real_cleared_check(self):
        import dispatch_capacity_evidence as Q
        jobs = Path(self._tmp.name) / "jobs.log"
        paused = {**PAUSE, "retry_at": None, "source_attempt_id": "att-dead", "harness": "codex"}
        for ok in (True, False):
            with self.subTest(usage_ok=ok):
                clock = [RETRY_EPOCH - 3600]
                armed = C.arm({**paused, "route_id": f"rt-{ok}"}, "/r/route.json", jobs, environ={},
                              now=lambda: clock[0], spawn=lambda *a, **k: None)
                path = Path(armed["record"])
                record = json.loads(path.read_text())
                clock[0] = C._epoch(record["retry_at"]) - 3 * C.RECHECK_SECONDS
                starts, notices = [], []
                done = SimpleNamespace(returncode=0, stdout=json.dumps({"state": "running"}) + "\n")
                def sleep(seconds):
                    clock[0] += seconds
                with mock.patch.object(Q, "attempt_model", return_value="gpt-x"), \
                     mock.patch.object(Q, "usage_states", return_value={"codex": "ok" if ok else "limited(later)"}), \
                     mock.patch.object(C, "_notify", side_effect=lambda rec, rcp, capped=False, env=None: notices.append((rec, capped))):
                    C.run(path, sleep=sleep, now=lambda: clock[0], cleared=C._cleared,
                          call=lambda argv, **kw: starts.append(clock[0]) or done)
                self.assertEqual(len(starts), 1)
                self.assertFalse(path.exists())   # the name is free for a start that pauses again
                moved = list(path.parent.glob(path.stem + ".*.json"))
                self.assertEqual(len(moved), 1)
                if ok:
                    self.assertLess(starts[0], C._epoch(record["retry_at"]))
                    self.assertTrue(json.loads(moved[0].read_text())["early"])
                    self.assertFalse(notices[0][1])
                else:
                    self.assertGreaterEqual(starts[0], C._epoch(record["retry_at"]))   # only at the cap
                    self.assertTrue(notices[0][1])

    def test_an_unresolved_source_model_waits_for_the_original_reset(self):
        import dispatch_capacity_evidence as Q
        self.claude_pause(source_attempt_id="")
        self.clock[0] = RETRY_EPOCH - 1800
        starts = []
        with mock.patch.object(Q, "attempt_model", return_value=None), \
             mock.patch.object(Q, "usage_states", return_value={"claude": "ok"}) as states, \
             mock.patch.object(C, "_notify"):
            C.run(self.path, sleep=self.sleep, now=lambda: self.clock[0], cleared=C._cleared,
                  call=lambda *a, **k: starts.append(self.clock[0]) or SimpleNamespace(returncode=0, stdout="{}"))
        states.assert_not_called()
        self.assertEqual(starts, [RETRY_EPOCH + C.SLACK_SECONDS])
        self.assertNotIn("early", json.loads(self.path.read_text()))

    def test_a_removed_record_ends_the_wait(self):
        def sleep(seconds):
            self.clock[0] += seconds
            self.path.unlink(missing_ok=True)
        self.assertEqual(C.run(self.path, sleep=sleep, now=lambda: self.clock[0],
                               call=lambda *a, **k: self.fail("ran after removal"),
                               follow=lambda path: self.fail("offered a removed record")), 0)

    def test_each_wait_step_offers_the_record_to_the_installed_release_before_the_resume(self):
        events = []
        done = SimpleNamespace(returncode=0, stdout="{}\n")

        def sleep(seconds):
            events.append("sleep")
            self.clock[0] += seconds
        with mock.patch.object(C, "_notify"):
            C.run(self.path, sleep=sleep, now=lambda: self.clock[0],
                  call=lambda argv, **kw: events.append("start") or done,
                  follow=lambda path: events.append(("follow", path)))
        steps = events.count("sleep")
        self.assertGreater(steps, 1)
        self.assertEqual(events, ["sleep", ("follow", self.path)] * steps + ["start"])

    def test_a_steady_wait_reads_only_the_pointer_and_a_moved_one_hands_over_its_record(self):
        import peer_obligations
        with mock.patch("parent_next_directive.release_moved", return_value=False) as moved, \
             mock.patch.object(peer_obligations, "follow_installed_release") as follow:
            C.follow_installed_release(self.path)
        moved.assert_called_once_with(C.ROOT)
        follow.assert_not_called()
        with mock.patch("parent_next_directive.release_moved", return_value=True), \
             mock.patch.object(peer_obligations, "follow_installed_release",
                               side_effect=OSError("fixture")) as follow:
            C.follow_installed_release(self.path)
        follow.assert_called_once_with(C.__file__, ["run", "--record", str(self.path)])


class ReceiptAndNoticeTest(unittest.TestCase):
    def test_the_start_receipt_says_the_runtime_resumes_it(self):
        import work_start
        armed = {"record": "/x.json", "resume_at": PAUSE["retry_at"], "state": "armed"}
        with mock.patch.object(C, "arm", return_value=armed):
            result = work_start._arm_capacity_resume(dict(PAUSE), "/r/route.json", "/j/jobs.log")
        self.assertEqual((result["parent_next"], result["required_action"], result["auto_resume"]),
                         ("end-turn", "wait-for-auto-resume", armed))
        with mock.patch.object(C, "arm", return_value=None):
            self.assertEqual(work_start._arm_capacity_resume(dict(PAUSE), "/r", "/j"), PAUSE)

    def test_a_launch_resume_receipt_ends_the_turn_and_says_nothing_ran(self):
        import work_start
        pause = {"state": "needs-attention", "reason": "owner-launch-not-started",
                 "required_action": "resume-later", "route_id": PAUSE["route_id"]}
        armed = {"record": "/x.json", "resume_at": "2026-10-07T12:01:00Z", "state": "armed",
                 "cause": "launch-not-started"}
        with mock.patch.object(C, "arm", return_value=armed):
            result = work_start._arm_capacity_resume(dict(pause), "/r/route.json", "/j/jobs.log")
        self.assertEqual((result["parent_next"], result["required_action"], result["parent_next_reason"]),
                         ("end-turn", "wait-for-auto-resume", "launch-auto-resume"))
        self.assertIn("did not start and nothing ran", result["next_step"])
        # Reported as the pause it is, with its time, the same shape as a start-budget pause.
        self.assertEqual((result["state"], result["retry_at"]), ("waiting-capacity", armed["resume_at"]))
        with mock.patch.object(C, "arm", return_value=None):
            self.assertEqual(work_start._arm_capacity_resume(dict(pause), "/r", "/j"), pause)   # unarmed: unchanged

    def test_unarmed_frame_replacement_requires_receipt_inspection(self):
        import work_start
        pause = {"state": "needs-attention", "reason": "replacement-launch-not-started",
                 "required_action": "resume-later", "parent_next": "bounded-wait"}
        with mock.patch.object(C, "arm", return_value=None):
            result = work_start._arm_capacity_resume(pause, "/r", "/j")
        self.assertEqual((result["required_action"], result["parent_next"], result["parent_next_command"]),
                         ("inspect-preparation", "inspect-receipt", ""))
        self.assertIn("will not restart automatically", result["next_step"])

    def test_frame_and_unit_recheck_notice_does_not_claim_restart(self):
        record = {"route_id": "rt-probe", "jobs": "/tmp/jobs", "route_file": "/tmp/route",
                  "retry_at": "2026-10-07T12:00:00Z", "cause": "launch-not-started"}
        with mock.patch("session_identity.identity", return_value=SimpleNamespace(
                known=True, harness="codex", session_id="sid-test")), \
             mock.patch("session_notice.notify") as notify:
            for reason in ("frame-outcome-needs-inspection", "unit-outcome-needs-inspection"):
                C._notify(record, {"state": "needs-attention", "reason": reason,
                    "parent_next": "compose", "parent_next_command": "compose-fixture"})
                text = notify.call_args.kwargs["text"]
                self.assertIn("replacement did not restart", text)
                self.assertNotIn("started again", text)
                if reason.startswith("unit-"):
                    self.assertIn("compose-fixture", text)

    def test_a_start_budget_resume_receipt_ends_the_turn_instead_of_asking_for_a_report(self):
        import work_start
        pause = {"state": "waiting-capacity", "reason": "launch-capacity-wait",
                 "required_action": "report-capacity-wait", "route_id": PAUSE["route_id"],
                 "retry_at": PAUSE["retry_at"]}
        armed = {"record": "/x.json", "resume_at": PAUSE["retry_at"], "state": "armed", "cause": "launch-capacity"}
        with mock.patch.object(C, "arm", return_value=armed):
            result = work_start._arm_capacity_resume(dict(pause), "/r/route.json", "/j/jobs.log")
        self.assertEqual((result["parent_next"], result["required_action"], result["parent_next_reason"]),
                         ("end-turn", "wait-for-auto-resume", "launch-capacity-auto-resume"))
        self.assertIn("worker start budget is full", result["next_step"])

    def test_auto_resumed_start_reaching_needs_interview_is_in_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text("")
            record = {"route_id": PAUSE["route_id"], "retry_at": PAUSE["retry_at"], "jobs": str(jobs)}
            with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sid-8"}, clear=True):
                C._notify(record, {"state": "needs-interview", "required_action": "prepare-frame-question"})
            import dispatch_session_sweep as sweep
            claimed, _ = sweep.sweep_deliver(jobs.parent, "claude-parent-runtime", "sid-8")
            text = sweep.delivery_context([(jobs.parent, claimed)])
            self.assertIn("a question is waiting for the person", text)
            self.assertIn("prepare-frame-question", text)

    def test_the_owning_session_gets_one_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text("")
            record = {"route_id": PAUSE["route_id"], "retry_at": PAUSE["retry_at"], "jobs": str(jobs)}
            with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sid-9"}, clear=True):
                C._notify(record, {"state": "waiting-capacity", "retry_at": "2026-10-08T00:00:00Z"})
                C._notify(record, {"state": "waiting-capacity", "retry_at": "2026-10-08T00:00:00Z"})
            import dispatch_session_sweep as sweep
            claimed, _ = sweep.sweep_deliver(jobs.parent, "claude-parent-runtime", "sid-9")
            self.assertEqual(len(claimed), 1)
            text = sweep.delivery_context([(jobs.parent, claimed)])
            self.assertIn("paused again until 2026-10-08T00:00:00Z", text)
            self.assertIn("resumed after the usage limit reset", text)
            with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sid-9"}, clear=True):
                C._notify({**record, "retry_at": "2026-10-07T12:01:00Z", "cause": "launch-not-started"},
                          {"state": "running", "owner_attempt_id": "att-2"})
            claimed, _ = sweep.sweep_deliver(jobs.parent, "claude-parent-runtime", "sid-9")
            self.assertIn("started again after a launch that did not start",
                          sweep.delivery_context([(jobs.parent, claimed)]))
            with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sid-9"}, clear=True):
                C._notify({**record, "retry_at": "2026-10-07T12:01:30Z", "cause": "launch-capacity"},
                          {"state": "running", "owner_attempt_id": "att-3"})
            claimed, _ = sweep.sweep_deliver(jobs.parent, "claude-parent-runtime", "sid-9")
            self.assertIn("started again after the worker start budget freed",
                          sweep.delivery_context([(jobs.parent, claimed)]))
            # A start that failed (here: refused, no receipt) hands the parent the command again.
            route = Path(tmp) / f"{PAUSE['route_id']}.json"
            with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sid-9"}, clear=True):
                C._notify({**record, "retry_at": "2026-10-07T12:02:00Z", "cause": "answer", "exit_code": 2,
                           "route_file": str(route)}, {})
            claimed, _ = sweep.sweep_deliver(jobs.parent, "claude-parent-runtime", "sid-9")
            text = sweep.delivery_context([(jobs.parent, claimed)])
            self.assertIn("continued with the answer another session sent: state unknown", text)
            self.assertIn("start exited 2, run it again: ", text)
            self.assertIn(f"capability-route.py start --route {route}", text)
            self.assertIn("required_action=run-resume-command", text)
            with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sid-9"}, clear=True):
                C._notify({**record, "retry_at": "2026-10-07T12:03:00Z", "cause": "replacement",
                           "route_file": str(route), "exit_code": 0},
                          {"state": "needs-attention", "reason": "replacement-parent-identity-unproven"})
            claimed, _ = sweep.sweep_deliver(jobs.parent, "claude-parent-runtime", "sid-9")
            text = sweep.delivery_context([(jobs.parent, claimed)])
            self.assertIn("the parent's replacement start needs attention", text)
            self.assertIn("state needs-attention", text)
            self.assertNotIn("answer another session sent", text)

    def test_a_resume_that_needs_attention_reports_its_receipt_and_carries_no_command(self):
        # The closure review's cases: an owner receipt that asks for an inspection while its next_action is the
        # same command, and a long Korean path, under which a carried command outgrew the store's 2,048 bytes.
        import dispatch_session_sweep as sweep
        receipts = ({"state": "needs-attention", "reason": "replacement-input-unproven",
                     "required_action": "inspect-preparation", "next_action": "same-command", "retry_when": ""},
                    {"state": "needs-attention", "reason": "replacement-launch-timeout",
                     "required_action": "inspect-preparation"},
                    {"state": "needs-attention", "reason": "unit-outcome-needs-inspection",
                     "required_action": "compose-again"})
        for parts, receipt in product(([], ["한" * 68] * 4), receipts):
            with self.subTest(long=bool(parts), reason=receipt["reason"]), tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp, *parts) / "jobs.log"
                jobs.parent.mkdir(parents=True, exist_ok=True)
                jobs.write_text("")
                path = C.record_path(jobs, PAUSE["route_id"], PAUSE["retry_at"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"state": "armed", "route_id": PAUSE["route_id"], "jobs": str(jobs),
                                            "retry_at": PAUSE["retry_at"],
                                            "route_file": str(jobs.parent / f"{PAUSE['route_id']}.json")}))
                clock = [RETRY_EPOCH - 120]
                done = SimpleNamespace(returncode=0, stdout=json.dumps(receipt) + "\n")
                with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "sid-7"}, clear=True):
                    C.run(path, sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
                          now=lambda: clock[0], cleared=lambda record: False, follow=lambda path: None,
                          call=lambda argv, **kw: done)
                self.assertEqual(json.loads(path.read_text())["state"], "resumed")
                claimed, _ = sweep.sweep_deliver(jobs.parent, "claude-parent-runtime", "sid-7")
                self.assertEqual(len(claimed), 1)   # stored, the long path too
                text = sweep.delivery_context([(jobs.parent, claimed)])
                self.assertIn(f"resumed after the usage limit reset: state needs-attention, reason {receipt['reason']}",
                              text)
                self.assertNotIn("capability-route.py", text)
                self.assertIn("required_action=report-to-user", text)


if __name__ == "__main__":
    unittest.main()
