#!/usr/bin/env python3
"""Exercise start timing through the existing route, selector and wrapper entrypoints."""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py")
    os.execv(sys.executable, [sys.executable, runner, "--direct-run", sys.executable, *sys.orig_argv[1:]])

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from functools import wraps
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

import artifact_lifecycle
import artifact_producer as producer
import capacity_auto_resume
import dispatch_contract
import dispatch_lifecycle
import launch_receipt
import work_start

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT / "tools"))
import fixture_processes

PROMPT = "private-prompt-canary"
DETAIL = "private-error-canary"
SID = "private-session-canary"
EPOCH = 1_800_000_000
HARNESS = ("codex", "claude", "opencode")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROUTE = load("timing_route", "utilities/capability-route.py")


class Clock:
    def __init__(self):
        self.ns = 0

    def advance(self, milliseconds):
        self.ns += milliseconds * 1_000_000

    def monotonic_ns(self):
        return self.ns

    def monotonic(self):
        return self.ns / 1_000_000_000

    def time(self):
        return EPOCH + self.monotonic()

    def __getattr__(self, name):
        return getattr(time, name)


class PublicStartTimingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="start-call-")
        self.addCleanup(temporary.cleanup)
        self.addCleanup(fixture_processes.reap, temporary.name)
        self.root = Path(temporary.name)
        self.project = self.root / "private-project-canary"
        self.project.mkdir()
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.jobs = self.root / "jobs.log"
        self.jobs.touch()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for harness in HARNESS:
            binary = self.bin / harness
            binary.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            binary.chmod(0o700)
        self.patches = self.enterContext(ExitStack())
        self.patch(mock.patch.dict(os.environ, {
            "AGENT_HOME": str(ROOT), "AGENT_ARTIFACT_ROOT": str(self.artifacts),
            "AGENT_DISPATCH_JOBS": str(self.jobs), "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "XDG_STATE_HOME": str(self.root / "state"), "XDG_CONFIG_HOME": str(self.root / "config"),
            "CLAUDE_CODE_SESSION_ID": SID,
        }))
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "Fixture"],
                       check=True)
        producer.activate(self.artifacts, repository_id="repo_" + "a" * 32, artifact_root_id="root_" + "b" * 32,
                          w7={"campaign_id": "camp_" + "c" * 32})
        self.owner = load("timing_selector", "utilities/dispatch-owner.py")
        self.clock = Clock()
        self.patch(mock.patch.object(launch_receipt, "time", self.clock, create=True))
        self.patch(mock.patch.object(self.owner, "select_launch_lifecycle", return_value="detached"))
        self.events = []
        self.resume_spawn = mock.Mock(return_value=SimpleNamespace())

        arm = capacity_auto_resume.arm
        self.patch(mock.patch.object(capacity_auto_resume, "end_with_test"))
        self.patch(mock.patch.object(capacity_auto_resume, "arm", side_effect=lambda *args:
                                     arm(*args, spawn=self.resume_spawn)))
        self.usage_ms = 0
        self.capacity_ms = 0

        @wraps(self.owner._usage)
        def usage(*args, **kwargs):
            self.clock.advance(self.usage_ms)
            return dict.fromkeys(HARNESS, "ok")

        @wraps(self.owner._capacity.capacity_report)
        def capacity(*args, **kwargs):
            self.clock.advance(self.capacity_ms)
            return {"scores": dict.fromkeys(HARNESS, 80.0), "sources": dict.fromkeys(HARNESS, "fixture")}

        self.patch(mock.patch.object(self.owner, "_usage", usage))
        self.patch(mock.patch.object(self.owner._capacity, "capacity_report", capacity))

    def patch(self, patcher):
        return self.patches.enter_context(patcher)

    def delay(self, module, name, milliseconds):
        original = getattr(module, name)

        @wraps(original)
        def delayed(*args, **kwargs):
            self.clock.advance(milliseconds)
            return original(*args, **kwargs)

        self.patch(mock.patch.object(module, name, delayed))

    def route(self, harness, *, unit=None):
        route = ROUTE.compose_route(
            capability=None if unit else "autopilot-code",
            capability_mode=None if unit else "dev", shape=None if unit else "solo", graph=None, unit=unit,
            slug="synthetic-publish-" + uuid.uuid4().hex[:10], cwd=self.project, artifact_root=self.artifacts,
            registered_headless_evidence={"candidates": [
                {"harness": harness, "transport": "headless", "surface": "registered-headless",
                 "status": "supported", "probe_source": "fixture", "probe_time": "2026-11-30T14:00:00Z"},
            ]},
            work_request={"text": PROMPT, "owner_harness": harness}, unassigned=True, jobs=self.jobs,
        )
        return Path(artifact_lifecycle.admit_runtime_route(self.artifacts, route).route_file)

    def start(self, harness="codex", *, unit=None):
        path = self.route(harness, unit=unit)
        run_start = work_start.start_work

        def run_selector(command, **kwargs):
            self.events.append("selector")
            self.assertEqual(Path(command[1]).name, "dispatch-owner.py")
            if unit:
                node = command.index("--route-node")
                self.assertEqual(command[node + 1], "unit")
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                rc = self.owner.main(command[2:])
            return subprocess.CompletedProcess(command, rc, out.getvalue(), err.getvalue())

        with mock.patch.object(work_start, "start_work", side_effect=lambda *args, **kwargs:
                               run_start(*args, **kwargs, run=run_selector)), \
                mock.patch.object(sys, "argv", ["capability-route.py", "start", "--route", str(path),
                                                "--jobs", str(self.jobs)]), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(ROUTE.main(), 0)
        result = json.loads(out.getvalue().splitlines()[0])
        saved = json.loads(Path(result["receipt_file"]).read_text())["receipt"]
        # The printed launches are exactly the saved ones without the receipt
        # text, plus its slowest-call lines kept as small fields when present.
        expected = {key: value for key, value in saved["launches"][0].items() if key != "receipt"}
        for line in saved["launches"][0]["receipt"].splitlines():
            for key in ("wrapper_start_slowest", "owner_start_slowest"):
                if line.startswith(key + "="):
                    raw = line[len(key) + 1:].strip()
                    try:
                        expected[key] = json.loads(raw)
                    except ValueError:
                        expected[key] = raw
        self.assertEqual(result["launches"], [expected])
        self.assertEqual(len(saved["launches"]), 1)
        return saved, saved["launches"][0]

    def wrapper(self, *, spawn_ms=0):
        wrapper = load("timing_codex_wrapper", "adapters/codex/bin/dispatch-headless.py")
        detached = dispatch_lifecycle.reconcile_launch_lifecycle(
            "detached", {}, evidence={"lifecycle_selector_source": "host-like"})
        self.patch(mock.patch.object(wrapper, "reconcile_launch_lifecycle", return_value=detached))
        self.patch(mock.patch.object(wrapper, "check_runtime_projection", return_value=0))
        self.patch(mock.patch.object(wrapper, "ensure_runtime_home_projection", return_value=None))
        self.patch(mock.patch.object(wrapper, "nested_headless_network_enabled", return_value=False))
        self.patch(mock.patch.object(wrapper, "reserve_governor_token", return_value=("fixture", {})))
        self.patch(mock.patch.object(wrapper, "cancel_governor_reservation"))
        self.patch(mock.patch.object(wrapper, "launch_orphan_watch", return_value=0))
        self.patch(mock.patch.object(wrapper, "launch_reap_watch", return_value=0))
        self.patch(mock.patch.object(wrapper, "watch_early_death", return_value=None))
        child_attempts = {}

        def reservation_claim(governor, governor_root, reservation, proc, **kwargs):
            dispatch_contract.mark_attempt_launch_started(self.jobs, child_attempts[proc.pid], proc.pid)
            self.clock.advance(300_000)  # The post-spawn wait must never compete for the maximum.
            return {"state": "claimed"}

        self.patch(mock.patch.object(wrapper, "wait_governor_reservation_claim", reservation_claim))

        def run_wrapper(argv, env):
            self.events.append("wrapper")
            self.assertEqual(Path(argv[0]), ROOT / "adapters/codex/bin/dispatch-headless.py")
            with mock.patch.dict(os.environ, env, clear=True):
                return wrapper.main(argv)

        self.patch(mock.patch.object(self.owner, "run_owner_wrapper", run_wrapper))
        original_popen = subprocess.Popen

        def popen(command, *args, **kwargs):
            if len(command) < 2 or Path(command[1]).name != "launch-fence.py":
                return original_popen(command, *args, **kwargs)
            self.events.append("spawn")
            self.clock.advance(spawn_ms)
            gate = command[command.index("--gate-fd") + 1]
            failure = command[command.index("--failure-fd") + 1]
            parked_child = ("import os, signal, sys; gate, failure = map(int, sys.argv[1:]); "
                            "released = os.read(gate, 1); os.close(gate); os.close(failure); "
                            "signal.pause() if released else None")
            child = original_popen([sys.executable, "-c", parked_child, gate, failure], *args, **kwargs)
            child_attempts[child.pid] = command[command.index("--attempt-id") + 1]

            def reap_child():
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=5)

            self.addCleanup(reap_child)
            return child

        self.patch(mock.patch.object(subprocess, "Popen", popen))
        return wrapper

    def sample(self, launch, phase, call, target, elapsed_ms, ended_ms, outcome="return"):
        prefix = phase + "_start_slowest="
        matches = [line for line in launch["receipt"].splitlines() if line.startswith(prefix)]
        self.assertEqual(len(matches), 1, prefix + " missing or repeated in the start receipt")
        for private in (str(self.root), "private-project-canary", PROMPT, DETAIL, SID, launch["attempt_id"]):
            self.assertNotIn(private, matches[0])
        wanted = dict(call=call, target=target, elapsed_ms=elapsed_ms, ended_at=EPOCH + ended_ms / 1000,
                      outcome=outcome)
        self.assertEqual(json.loads(matches[0][len(prefix):]), wanted)
        return wanted

    def refuse_admission_at_deadline(self):
        tries = []

        def busy(root, **kwargs):
            self.assertEqual(root, self.artifacts)
            self.assertFalse(kwargs.get("resume_only"))
            tries.append(root)
            self.clock.advance(119_999 if len(tries) == 1 else 2)
            raise producer.artifact_admission.AdmissionBusy(DETAIL)

        self.usage_ms = 27
        self.patch(mock.patch.object(producer, "time", self.clock))
        self.patch(mock.patch.object(producer, "reconcile_root", return_value={"status": "unchanged"}))
        self.patch(mock.patch.object(producer, "begin", side_effect=busy))
        self.patch(mock.patch.object(self.owner, "run_owner_wrapper",
                                     side_effect=AssertionError("owner spawned a wrapper")))
        return tries

    def assert_admission_refusal(self, launch, tries):
        self.assertEqual(launch["exit_code"], 65)
        self.assertIn("status=unavailable\nadapter=-", launch["receipt"])
        self.assertIn("check=failed\nreason=admission-busy:admission lock held past 120s; "
                      "nothing started; run start again later\nchild_spawned=0", launch["receipt"])
        self.assertEqual(self.jobs.read_text(), "")
        self.assertEqual(len(tries), 2)
        self.assertNotIn("wrapper_start_slowest=", launch["receipt"])
        self.assertNotIn(DETAIL, launch["receipt"])
        self.owner.run_owner_wrapper.assert_not_called()
        self.assertEqual(self.events, ["selector"])

    def test_pre_wrapper_admission_timeout_keeps_original_refusal_and_arms_existing_resume(self):
        tries = self.refuse_admission_at_deadline()
        saved, launch = self.start("claude")
        self.assertEqual((saved["state"], saved["reason"], saved["launch_reason"], saved["owner_started"]),
                         ("waiting-capacity", "owner-launch-not-admitted", "admission-busy", False))
        self.assertEqual(saved["auto_resume"]["cause"], "launch-not-started")
        self.resume_spawn.assert_called_once()
        self.assertIn("status=eligible\nadapter=claude\nselection_source=explicit", launch["receipt"])
        self.assert_admission_refusal(launch, tries)
        winner = self.sample(launch, "owner", "prepare_route_artifact_env", "artifact-admission",
                             120_001, 120_028, "exception")
        print("admission-timeout", json.dumps(winner, sort_keys=True))

    def test_unit_admission_timeout_keeps_the_retry_and_records_the_refusal(self):
        tries = self.refuse_admission_at_deadline()
        saved, launch = self.start("claude", unit="general/explore")
        self.assertEqual((saved["state"], saved["reason"], saved["required_action"]),
                         ("needs-attention", "unit-launch-not-admitted", "resume-later"))
        self.assertEqual(saved["launch_reason"], "admission-busy:admission lock held past 120s; "
                         "nothing started; run start again later")
        self.assertEqual(saved["unit_attempt_id"], launch["attempt_id"])
        self.assertTrue(saved["resume_command"])
        self.assertFalse(saved["owner_started"])
        self.assertNotIn("auto_resume", saved)
        self.resume_spawn.assert_not_called()
        self.assert_admission_refusal(launch, tries)
        self.sample(launch, "owner", "prepare_route_artifact_env", "artifact-admission",
                    120_001, 120_028, "exception")

    def test_unit_successful_admission_can_win_independently_of_the_wrapper(self):
        self.usage_ms = 27
        self.delay(producer, "prepare_route_artifact_env", 118)
        self.wrapper(spawn_ms=16)
        saved, launch = self.start(unit="general/explore")
        self.assertEqual((saved["state"], launch["exit_code"]), ("running", 0), launch["receipt"])
        self.assertEqual(saved["unit_attempt_id"], launch["attempt_id"])
        self.assertEqual(self.events, ["selector", "wrapper", "spawn"])
        self.assertIn("child_spawned=1", launch["receipt"])
        self.assertIn("route_node=unit", self.jobs.read_text())
        self.sample(launch, "owner", "prepare_route_artifact_env", "artifact-admission", 118, 145)
        self.sample(launch, "wrapper", "spawn_worker", "worker-spawn", 16, 161)

    def test_usage_and_worker_home_each_win_their_own_receipt(self):
        self.usage_ms = 151_000
        self.capacity_ms = 60
        wrapper = self.wrapper(spawn_ms=25)
        self.delay(wrapper, "prepare_worker_home", 87_700)
        saved, launch = self.start()
        self.assertEqual(launch["exit_code"], 0, launch["receipt"])
        self.assertEqual((saved["state"], saved["owner_started"]), ("running", True), saved.get("reason"))
        self.assertEqual(self.events, ["selector", "wrapper", "spawn"])
        self.assertIn("child_spawned=1", launch["receipt"])
        self.assertNotIn("check=failed", launch["receipt"])
        owner = self.sample(launch, "owner", "_usage", "harness-usage", 151_000, 151_000)
        headless = self.sample(launch, "wrapper", "build_worker_home", "worker-home", 87_700, 238_760)
        print("success", json.dumps({"owner": owner, "wrapper": headless}, sort_keys=True))

    def test_registry_and_spawn_can_win_when_the_delay_moves(self):
        self.usage_ms = 81
        self.capacity_ms = 12
        self.delay(self.owner._allocation, "attempt_counts", 293)
        self.wrapper(spawn_ms=146)
        _, launch = self.start()
        self.assertEqual(launch["exit_code"], 0, launch["receipt"])
        self.assertEqual(self.events, ["selector", "wrapper", "spawn"])
        self.sample(launch, "owner", "attempt_counts", "allocation-registry", 293, 374)
        self.sample(launch, "wrapper", "spawn_worker", "worker-spawn", 146, 532)

    def test_successful_admission_and_effective_grant_can_win(self):
        self.delay(producer, "prepare_route_artifact_env", 118)
        wrapper = self.wrapper()
        self.delay(wrapper, "publish_effective_grant", 16)
        _, launch = self.start()
        self.assertEqual(launch["exit_code"], 0, launch["receipt"])
        self.sample(launch, "owner", "prepare_route_artifact_env", "artifact-admission", 118, 118)
        self.sample(launch, "wrapper", "publish_effective_grant", "execution-grant", 16, 134)

    def test_wrapper_binding_refusal_is_separate_from_owner_preparation(self):
        self.capacity_ms = 27
        wrapper = self.wrapper()

        @wraps(wrapper.bind_owner_launch)
        def fail_binding(*args):
            self.clock.advance(118)
            raise producer.ProducerError("admission-busy", DETAIL)

        self.patch(mock.patch.object(wrapper, "bind_owner_launch", fail_binding))
        _, launch = self.start()
        self.assertEqual(launch["exit_code"], 73, launch["receipt"])
        self.assertEqual(self.events, ["selector", "wrapper"])
        self.assertIn(f"check=failed\nreason=admission-busy\ndetail={DETAIL}\nchild_spawned=0", launch["receipt"])
        self.sample(launch, "owner", "capacity_report", "harness-capacity", 27, 27)
        self.sample(launch, "wrapper", "bind_owner_launch", "artifact-owner-binding", 118, 145, "exception")


@unittest.skipUnless(hasattr(launch_receipt, "observe_start_calls"), "base has no start call recorder")
class TimingBoundaryTest(unittest.TestCase):
    def test_zero_duration_ties_keep_the_first_call_and_emit_once(self):
        clock = Clock()
        result = object()

        def fast():
            return result

        with mock.patch.object(launch_receipt, "time", clock), redirect_stdout(io.StringIO()) as out:
            with launch_receipt.observe_start_calls("owner"):
                self.assertIs(launch_receipt.timed_start_call("first", fast), result)
                launch_receipt.timed_start_call("second", fast)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].split("=", 1)[1]),
                         dict(call="fast", target="first", elapsed_ms=0, ended_at=EPOCH, outcome="return"))

    def test_receipt_write_failure_cannot_replace_the_call_exception(self):
        original = OSError(DETAIL)

        def fail():
            raise original

        with mock.patch.object(launch_receipt, "print", side_effect=BrokenPipeError, create=True), \
                self.assertRaises(OSError) as raised, launch_receipt.observe_start_calls("wrapper"):
            launch_receipt.timed_start_call("artifact-owner-binding", fail)
        self.assertIs(raised.exception, original)

    def test_overlapping_invocations_hold_distinct_samples(self):
        entered = threading.Barrier(2, timeout=5)
        local = threading.local()
        records = {}
        clock = SimpleNamespace(monotonic_ns=lambda: local.elapsed, time=lambda: EPOCH)

        def record(line, **kwargs):
            records[local.label] = json.loads(line.split("=", 1)[1])

        def run(label, duration):
            local.label = label
            local.elapsed = 0

            def work():
                entered.wait()
                local.elapsed = duration * 1_000_000
                entered.wait()

            with launch_receipt.observe_start_calls("owner"):
                launch_receipt.timed_start_call(label, work)

        with mock.patch.object(launch_receipt, "time", clock), \
                mock.patch.object(launch_receipt, "print", side_effect=record, create=True), \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run, "first", 83)
            second = pool.submit(run, "second", 97)
            first.result()
            second.result()
        self.assertEqual({name: (sample["target"], sample["elapsed_ms"]) for name, sample in records.items()},
                         {"first": ("first", 83), "second": ("second", 97)})


if __name__ == "__main__":
    unittest.main()
