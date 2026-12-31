#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("progress", ROOT / "utilities/dispatch-progress.py")
P = importlib.util.module_from_spec(spec); spec.loader.exec_module(P)
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402
import dispatch_contract as D  # noqa: E402
from tools.fleet import model
from split_module_fixture import patch_split  # noqa: E402


class ProgressTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.base = Path(self.tmp.name)
        self.jobs = self.base / "jobs.log"; self.home = self.base / "home"
        # The watchdog stops a worker with SIGINT; a run started as a background job hands down SIG_IGN.
        self.proc = subprocess.Popen(["sleep", "60"], start_new_session=True,
                                     preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        start = (Path("/proc") / str(self.proc.pid) / "stat").read_text().split()[21]
        self.proc_start = start
        self.pid_namespace = os.readlink("/proc/self/ns/pid")
        self.attempt = unique_attempt_id("att-0123456789abcdef")
        self.scope=self.base/"scope";self.scope.mkdir()
        pipe = (
            "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,"
            f"capability=code-test,route_id=rt-1,route_node=test,attempt_id={self.attempt},"
            f"pid={self.proc.pid},pid_start={start},pgid={self.proc.pid},"
            f"pid_observer_ns={self.pid_namespace},write_scope={self.scope}"
        )
        self.jobs.write_text(f"2026-07-16T00:00:00Z\topen\t/repo\t{self.base}\tstage\t{pipe}\n")

    def tearDown(self):
        if self.proc.poll() is None: self.proc.kill()
        self.proc.wait(); self.tmp.cleanup()

    def args(self, **kw):
        values = dict(jobs=self.jobs, agent_home=self.home, attempt_id=self.attempt,
                      route_id="rt-1", route_node="test", phase="launch", kind="registry",
                      evidence="pid-annotated", progress_window_seconds=10,
                      watchdog_max_windows=2, apply=False)
        values.update(kw); return type("Args", (), values)()

    def _stall_metadata(self, attempt=None, *, log_file=None, **extra):
        attempt = attempt or self.attempt
        lines = self.jobs.read_text().splitlines()
        fields = next(line.split("\t") for line in lines
                      if D.parse_registry_metadata(line.split("\t")[5]).get("attempt_id") == self.attempt)
        metadata = D.parse_registry_metadata(fields[5])
        metadata.update(attempt_id=attempt, harness="codex", worker_type="stage",
                        parent_sid="parent-fixture",
                        parent_completion_delivery="codex-native-queue", **extra)
        if log_file is not None:
            metadata["log_file"] = str(log_file)
        fields[5] = ",".join(f"{key}={value}" for key, value in metadata.items())
        if attempt != self.attempt:
            fields[1] = "open"
            self.jobs.write_text("\n".join(lines + ["\t".join(fields)]) + "\n")
        else:
            self.jobs.write_text("\t".join(fields) + "\n")
        return metadata

    def test_sd_open_38_launch_seed_behind_a_later_heartbeat_is_a_floor_not_a_regression(self):
        """#9 root cause (cairn W15a/W15b, six stages): the wrapper seeds `launch`
        at spawn, the worker heartbeats past it, then the launcher's own seed
        `--phase launch` failed `progress-phase-regression` and that exit was
        reported as `progress-watchdog-fail-closed`."""
        P.heartbeat(self.args(phase="analysis", kind="tool", evidence="reading"), 5)
        kept = P.heartbeat(self.args(if_absent=True), 6)
        self.assertEqual((kept["phase"], kept["evidence"]), ("analysis", "reading"))
        # first seed on an empty state still writes launch
        heartbeat_path = P.state_paths(D.dispatch_state_root(self.jobs), self.attempt)[0]
        heartbeat_path.unlink()
        seeded = P.heartbeat(self.args(if_absent=True), 7)
        self.assertEqual(seeded["phase"], "launch")
        code = P.main(["dispatch-progress.py", "heartbeat", "--attempt-id", self.attempt,
                       "--route-id", "rt-1", "--route-node", "test", "--jobs", str(self.jobs),
                       "--phase", "launch", "--kind", "registry", "--evidence", "x", "--if-absent"])
        self.assertEqual(code, 0)

    def test_phase_is_current_work_and_test_can_return_to_tool(self):
        test=P.heartbeat(self.args(phase="test",kind="test",evidence="test-1"),1)
        tool=P.heartbeat(self.args(phase="tool",kind="tool",evidence="inspect-failure"),2)
        self.assertEqual(tool["sequence"],test["sequence"]+1)
        self.assertEqual(P.heartbeat(self.args(phase="tool",kind="tool",evidence="inspect-failure"),3),tool)

    def test_supervised_claude_owner_progress_follows_its_announced_transcript(self):
        from claude_project_dir import encode_project_dir
        cwd = self.base / "owner-worktree"; cwd.mkdir()
        runtime_home = self.base / "worker-home"
        session = "10000064-0000-4000-8000-000000000072"
        receipt = self.base / "owner.claude.jsonl"
        receipt.write_text("".join(json.dumps(row) + "\n" for row in (
            {"type": "dispatch.supervisor.session", "parent_attempt_id": self.attempt,
             "session_id": session, "cwd": str(cwd)},
            {"type": "dispatch.supervisor.turn-started"})))
        transcript = runtime_home / "projects" / encode_project_dir(str(cwd)) / f"{session}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "call-1", "input": {"secret": "x"}}]}}) + "\n")
        metadata = {"log_file": str(receipt), "runtime_home": str(runtime_home)}
        first = P.runtime_tool_progress(metadata)
        self.assertEqual(first, ["claude", "call-1", "tool_use"])
        with transcript.open("a") as out:
            out.write(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "call-1", "content": "private"}]}}) + "\n")
        self.assertEqual(P.runtime_tool_progress(metadata, first), ["claude", "call-1", "tool_result"])
        # Without the transcript the receipt log stays the source: no progress is invented.
        self.assertEqual(P.runtime_tool_progress({"log_file": str(receipt)}, first), first)

    def test_native_tool_progress_replaces_per_tool_model_heartbeat(self):
        log=self.base/"worker.jsonl"
        # This exact log path is registered before observing the runtime.
        text=self.jobs.read_text().rstrip()+",log_file="+str(log)+"\n"
        self.jobs.write_text(text)
        fixtures=[
            ({"type":"item.started","item":{"id":"cmd-1","type":"command_execution","command":"private text"}},
             {"type":"item.completed","item":{"id":"cmd-1","type":"command_execution","aggregated_output":"private output"}}),
            ({"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-1","input":{"secret":"x"}}]}},
             {"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"call-1","content":"private output"}]}}),
            ({"type":"tool_use","part":{"type":"tool","callID":"call-2","state":{"status":"running","input":{"secret":"x"}}}},
             {"type":"tool_use","part":{"type":"tool","callID":"call-2","state":{"status":"completed","output":"private output"}}}),
        ]
        for i,(started,finished) in enumerate(fixtures):
            with self.subTest(runtime=i):
                log.write_text(json.dumps(started)+"\n")
                event=P.runtime_tool_progress({"log_file":str(log)})
                self.assertIsNotNone(event)
                self.assertNotIn("private",json.dumps(event))
                with log.open("a") as out:out.write(json.dumps(finished)+"\n")
                completed=P.runtime_tool_progress({"log_file":str(log)},event)
                self.assertNotEqual(completed,event)
                with log.open("a") as out:out.write(json.dumps(finished)+"\n")
                self.assertEqual(P.runtime_tool_progress({"log_file":str(log)},completed),completed)
                # Arbitrarily long speech cannot grant progress or erase the last tool.
                with log.open("a") as out:out.write(json.dumps({"type":"text","text":"speech"*50000})+"\n")
                self.assertEqual(P.runtime_tool_progress({"log_file":str(log)},completed),completed)
        log.write_text(json.dumps(fixtures[0][0])+"\n")
        first=P.watchdog(self.args(),0)
        with log.open("a") as out:out.write(json.dumps(fixtures[0][1])+"\n")
        second=P.watchdog(self.args(),9)
        self.assertEqual(second["last_progress_at"],9)
        with log.open("a") as out:out.write(json.dumps({"type":"text","text":"more words"})+"\n")
        third=P.watchdog(self.args(),18)
        self.assertEqual(third["last_progress_at"],9)
        self.assertFalse(third.get("terminal_action"))
        fourth=P.watchdog(self.args(),20)
        self.assertEqual(fourth["action"],"warning")

    def test_stall_notifies_without_signal_failure_or_retry_then_progress_resumes(self):
        text=self.jobs.read_text().rstrip()+",parent_sid=thread-fixture,parent_completion_delivery=codex-native-queue\n"
        self.jobs.write_text(text)
        P.heartbeat(self.args(), 0)
        execution=SimpleNamespace(state="active",reason="runtime-command-live",identities=())
        with mock.patch.object(D,"attempt_execution_observation",return_value=execution), \
             mock.patch.object(P.supervision,"_attempt_human_wait",return_value=False), \
             mock.patch("peer_obligations.ensure_normal_runner"):
            first=P.watchdog(self.args(),10)
            self.assertEqual(first["action"],"warning")
        original=self.jobs.read_bytes()
        with mock.patch.object(D,"attempt_execution_observation",return_value=execution), \
             mock.patch.object(P.supervision,"_attempt_human_wait",return_value=False), \
             mock.patch("peer_obligations.ensure_normal_runner"), \
             mock.patch.object(P,"signal_authoritative_process_group") as signal:
            second=P.watchdog(self.args(apply=True),20)
            again=P.watchdog(self.args(apply=True),30)
        signal.assert_not_called()
        self.assertEqual(second["action"],"no-progress")
        self.assertTrue(second["supervision_notice_ids"],second)
        self.assertEqual(second["supervision_notice_ids"],again["supervision_notice_ids"])
        notice=P.supervision.pending_delivery.read(self.jobs.parent,"thread-fixture",
            second["supervision_notice_ids"][0])
        self.assertEqual(notice["receipt"]["reason"],"attempt-stalled")
        self.assertEqual(notice["receipt"]["monitored_attempt_ids"],[self.attempt])
        self.assertEqual(notice["state"],"pending")
        self.assertFalse(second.get("terminal_action"))
        self.assertIsNone(self.proc.poll())
        self.assertEqual(self.jobs.read_bytes(),original)
        P.heartbeat(self.args(phase="tool",kind="tool",evidence="slow-tool-finished"),31)
        self.assertEqual(P.watchdog(self.args(apply=True),31)["action"],"observe")
        # A later successful commit remains the sole terminal authority.
        self.proc.terminate();self.proc.wait(timeout=5)
        fields=self.jobs.read_text().strip().split("\t")
        fields[1]="done";fields[5]+=",note=completed-marker,failure_class=pass"
        self.jobs.write_text("\t".join(fields)+"\n")
        self.assertEqual(P.watchdog(self.args(apply=True),32)["terminal_action"],"registry-terminal")

    def test_long_native_command_and_exact_verification_lease_suppress_stall(self):
        log = self.base / "codex.jsonl"
        metadata = self._stall_metadata(log_file=log)
        started = {"type": "item.started", "item": {"id": "cmd-long",
                   "type": "command_execution", "command": "sleep"}}
        log.write_text(json.dumps(started) + "\n")
        execution = D.AttemptExecutionObservation("active", "runtime-command-live")
        with mock.patch.object(D, "attempt_execution_observation", return_value=execution), \
             mock.patch.object(P.supervision, "_attempt_human_wait", return_value=False):
            P.supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=10, row=("open", metadata), worktree=str(self.base))
            # PR #1592 R2: the start record alone is not progress past the quiet windows;
            # the exact tool command started for it still running is.
            with mock.patch.object(P.supervision, "_running_tool_command", return_value=(11.0, "sleep")):
                running = P.supervision.update_attempt_stall_observation(
                    self.jobs, self.attempt, now=1000, row=("open", metadata), worktree=str(self.base))
            self.assertEqual((running["state"], running["reason"]),
                             ("active", "native-tool-active"))
            with mock.patch.object(P.supervision, "_running_tool_command", return_value=None):
                pinned = P.supervision.update_attempt_stall_observation(
                    self.jobs, self.attempt, now=1000, row=("open", metadata), worktree=str(self.base))
            self.assertEqual((pinned["state"], pinned["reason"]),
                             ("stalled", "no-comparable-progress"))
            log.write_text(json.dumps({"type": "item.completed", "item": {
                "id": "cmd-long", "type": "command_execution"}}) + "\n")
            completed = P.supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=1001, row=("open", metadata), worktree=str(self.base))
            self.assertEqual(completed["state"], "active")
            self.assertEqual(completed["quiet_windows"], 0)

            self._verification_lease(self.proc, deadline=2000)
            lease = P.supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=1200, row=("open", metadata), worktree=str(self.base))
            self.assertEqual((lease["state"], lease["reason"]),
                             ("active", "exact-verification-lease"))

    def test_started_native_tool_with_a_live_unclassified_command_remains_active(self):
        log = self.base / "codex-unclassified.jsonl"
        metadata = self._stall_metadata(log_file=log)
        log.write_text(json.dumps({"type": "item.started", "item": {
            "id": "cmd-exact", "type": "command_execution"}}) + "\n")
        execution = D.AttemptExecutionObservation(
            "unknown", "attempt-process-role-unclassified",
            ((101, "11", "unclassified:bash"),))
        with mock.patch.object(D, "attempt_execution_observation", return_value=execution), \
             mock.patch.object(P.supervision, "_attempt_human_wait", return_value=False):
            observation = P.supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=1000, row=("open", metadata), worktree=str(self.base))
        self.assertEqual((observation["state"], observation["reason"]),
                         ("active", "native-tool-process-live"))

    def test_exact_terminal_result_without_route_settlement_is_distinguished(self):
        log = self.base / "terminal-result.jsonl"
        metadata = self._stall_metadata(log_file=log)
        log.write_text(json.dumps({"type": "turn.completed", "exit_code": 0}) + "\n")
        absent = D.AttemptExecutionObservation("absent", "carrier-only")
        with mock.patch.object(D, "attempt_execution_observation", return_value=absent), \
             mock.patch.object(P.supervision, "_attempt_human_wait", return_value=False):
            observation = P.supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=100, row=("open", metadata), worktree=str(self.base))
        self.assertEqual((observation["state"], observation["reason"]),
                         ("stalled", "settlement-unresolved"))

    def test_raised_human_wait_suppresses_absence_but_unverifiable_process_is_check_only(self):
        metadata = self._stall_metadata()
        absent = D.AttemptExecutionObservation("absent", "carrier-only")
        with mock.patch.object(D, "attempt_execution_observation", return_value=absent), \
             mock.patch.object(P.supervision, "_attempt_human_wait", return_value=True):
            waiting = P.supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=100, row=("open", metadata), worktree=str(self.base))
            self.assertEqual((waiting["state"], waiting["reason"]),
                             ("waiting", "raised-human-gate"))
        with mock.patch.object(D, "attempt_execution_observation", return_value=absent), \
             mock.patch.object(P.supervision, "_attempt_human_wait", return_value=False):
            no_gate = P.supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=101, row=("open", metadata), worktree=str(self.base))
            self.assertEqual((no_gate["state"], no_gate["reason"]),
                             ("stalled", "execution-absent"))

        unknown_meta = self._stall_metadata("att-unknown-observer")
        unknown = D.AttemptExecutionObservation("unknown", "observer-namespace-mismatch")
        with mock.patch.object(D, "attempt_execution_observation", return_value=unknown), \
             mock.patch.object(P.supervision, "_attempt_human_wait", return_value=False):
            first = P.supervision.update_attempt_stall_observation(
                self.jobs, "att-unknown-observer", now=100, row=("open", unknown_meta),
                worktree=str(self.base))
            later = P.supervision.update_attempt_stall_observation(
                self.jobs, "att-unknown-observer", now=701, row=("open", unknown_meta),
                worktree=str(self.base))
        self.assertEqual(first["state"], "observing")
        self.assertEqual((later["state"], later["execution_reason"]),
                         ("unknown", "observer-namespace-mismatch"))

    def test_closed_row_consumes_portable_receipt_but_cached_observation_cannot(self):
        self.proc.terminate(); self.proc.wait(timeout=5)
        fields = self.jobs.read_text().strip().split("\t")
        metadata = D.parse_registry_metadata(fields[5])
        metadata.update(pid_scope="namespace-local", pid_ns="pid:[foreign-fixture]",
            pid_observer_ns="pid:[foreign-fixture]", launch_lifecycle="detached",
            launch_outcome="governed-process-group-drained", group_reap_proof=D.GROUP_REAP_PROOF,
            group_reap_pgid=metadata["pgid"], attempt_descendant_proof=D.ATTEMPT_DESCENDANT_PROOF,
            attempt_descendant_observer_ns="pid:[foreign-fixture]", note="completed-marker")
        fields[1] = "done"
        fields[5] = ",".join(f"{k}={v}" for k,v in metadata.items())
        self.jobs.write_text("\t".join(fields)+"\n")
        result = P.watchdog(self.args(), 10)
        self.assertEqual(result["terminal_action"], "registry-terminal", result)
        # The same cached action and portable receipt on an open row do not
        # grant terminal authority. Nor does an incomplete receipt on a closed row.
        fields[1] = "open"
        self.jobs.write_text("\t".join(fields)+"\n")
        result = P.watchdog(self.args(), 11)
        self.assertEqual(result["terminal_action"], "", result)
        self.assertEqual(result["action"], "fail-closed-process-unverifiable")
        fields[1] = "done"
        metadata.pop("group_reap_proof")
        fields[5] = ",".join(f"{k}={v}" for k,v in metadata.items())
        self.jobs.write_text("\t".join(fields)+"\n")
        result = P.watchdog(self.args(), 12)
        self.assertEqual(result["terminal_action"], "", result)

    def _verification_lease(self, process, *, deadline=100):
        lease = self.base / "verification-leases" / f"{self.attempt}.json"
        lease.parent.mkdir(parents=True, exist_ok=True)
        start = P.process_start_ticks(process.pid)
        command = self._exec_cmdline(process)
        lease.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "attempt_id": self.attempt,
                    "route_id": "rt-1",
                    "route_node": "test",
                    "command_digest": hashlib.sha256(command).hexdigest(),
                    "pid": process.pid,
                    "pid_start": start,
                    "pgid": process.pid,
                    "started_at": 0,
                    "deadline": deadline,
                }
            ),
            encoding="utf-8",
        )
        return lease

    @staticmethod
    def _exec_cmdline(process):
        # Popen can return while the child's exec is still setting up its
        # arguments; until then /proc/<pid>/cmdline reads empty.
        expected = b"\0".join(os.fsencode(arg) for arg in process.args)
        path = Path("/proc") / str(process.pid) / "cmdline"
        for _ in range(500):
            command = path.read_bytes().rstrip(b"\0")
            if command == expected:
                break
            time.sleep(0.01)
        return command

    @staticmethod
    def _stop_process(process):
        if process.poll() is None:
            process.kill()
        process.wait()

    def test_live_bounded_verification_lease_pauses_quiet_windows(self):
        verification = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(self._stop_process, verification)
        self._verification_lease(verification)
        P.heartbeat(self.args(), 0)
        first = P.watchdog(self.args(), 10)
        second = P.watchdog(self.args(), 20)
        self.assertEqual(first["action"], "background-active")
        self.assertEqual(second["quiet_windows"], 0)
        (self.base / "verification-leases" / f"{self.attempt}.json").unlink()
        resumed = P.watchdog(self.args(), 30)
        self.assertEqual((resumed["action"], resumed["quiet_windows"]), ("warning", 1))

    def test_expired_verification_lease_does_not_exempt_stall(self):
        verification = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(self._stop_process, verification)
        self._verification_lease(verification, deadline=5)
        P.heartbeat(self.args(), 0)
        state = P.watchdog(self.args(), 10)
        self.assertEqual((state["action"], state["quiet_windows"]), ("warning", 1))

    def test_foreign_and_digest_mismatched_verification_lease_fail_closed(self):
        verification = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(self._stop_process, verification)
        lease = self._verification_lease(verification)
        P.heartbeat(self.args(), 0)
        value = json.loads(lease.read_text(encoding="utf-8"))
        value["attempt_id"] = "att-foreign"
        lease.write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual(P.watchdog(self.args(), 10)["action"], "warning")
        P.heartbeat(
            self.args(phase="tool", kind="tool", evidence="digest-round"), 20
        )
        value["attempt_id"] = self.attempt
        value["command_digest"] = "d" * 64
        lease.write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual(P.watchdog(self.args(), 30)["action"], "observe")
        self.assertEqual(P.watchdog(self.args(), 40)["action"], "warning")

    def test_pid_reused_verification_lease_fails_closed(self):
        verification = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(self._stop_process, verification)
        lease = self._verification_lease(verification)
        value = json.loads(lease.read_text(encoding="utf-8"))
        value["pid_start"] = "1"
        lease.write_text(json.dumps(value), encoding="utf-8")
        P.heartbeat(self.args(), 0)
        self.assertEqual(P.watchdog(self.args(), 10)["action"], "warning")

    def test_checked_verification_helper_registers_and_removes_exact_lease(self):
        helper = ROOT / "utilities/verification-background-lease.py"
        lease = self.base / "verification-leases" / f"{self.attempt}.json"
        runner = subprocess.Popen(
            [
                sys.executable,
                str(helper),
                "--timeout",
                "2",
                "--memory-budget",
                "64MiB",
                "--",
                sys.executable,
                "-c",
                "import time; time.sleep(0.3)",
            ],
            env={
                **os.environ,
                "AGENT_DISPATCH_ATTEMPT_ID": self.attempt,
                "AGENT_DISPATCH_JOBS": str(self.jobs),
            },
        )
        self.addCleanup(self._stop_process, runner)
        for _ in range(100):
            if lease.is_file():
                break
            time.sleep(0.01)
        self.assertTrue(lease.is_file())
        value = json.loads(lease.read_text(encoding="utf-8"))
        self.assertEqual(value["attempt_id"], self.attempt)
        self.assertEqual(value["route_id"], "rt-1")
        self.assertEqual(value["memory_budget_bytes"], 64 * 1024**2)
        self.assertEqual(value["memory_budget_source"], "option")
        self.assertEqual(value["memory_budget_option"], "64MiB")
        self.assertIsNotNone(P.verification_lease(self.args(), time.time()))
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assertFalse(lease.exists())

    def test_speech_is_not_progress_and_heartbeat_resets(self):
        P.heartbeat(self.args(), 0)
        P.watchdog(self.args(), 10)
        (self.home / "speech.log").parent.mkdir(parents=True, exist_ok=True)
        (self.home / "speech.log").write_text("still working")
        self.assertEqual(P.watchdog(self.args(), 20)["quiet_windows"], 2)
        reset = P.heartbeat(self.args(phase="tool", kind="tool", evidence="call-1"), 21)
        self.assertEqual(reset["sequence"], 2)
        self.assertEqual(P.watchdog(self.args(), 21)["quiet_windows"], 0)

    def test_pid_reuse_fails_closed_and_single_classifier(self):
        text = self.jobs.read_text().replace("pid_start=", "pid_start=999")
        self.jobs.write_text(text)
        self.assertEqual(P.inspect(self.args(), 0)["state"], "dead")
        self.assertIs(P.classify_attempt_evidence, model.classify_attempt_evidence)
        self.assertEqual(P.ATTEMPT_CLASSIFIER_SOURCE, model.ATTEMPT_CLASSIFIER_SOURCE)

    def test_exact_descendant_keeps_progress_working_without_heartbeat(self):
        text = self.jobs.read_text().replace(
            f"pid={self.proc.pid},pid_start={self.proc_start},pgid={self.proc.pid},",
            f"pid=7,pid_start=1,pgid=7,pid_scope=namespace-local,"
            "pid_ns=pid:[inner],pid_observer_ns=pid:[outer],")
        self.jobs.write_text(text)
        with patch_split(P, "authoritative_process_identities", return_value=()), \
             patch_split(P, "attempt_tagged_descendants",
                               return_value=SimpleNamespace(state="populated")):
            verdict = P.inspect(self.args(), 99000.0)
        self.assertEqual((verdict["state"], verdict["source"]),
                         ("working", "namespace"))

    def test_stall_has_no_signal_permission_dependency(self):
        P.heartbeat(self.args(), 0)
        P.watchdog(self.args(), 10)
        with mock.patch.object(P.os, "killpg", side_effect=PermissionError):
            state = P.watchdog(self.args(apply=True), 20)
        self.assertEqual(state["action"], "no-progress")
        row = self.jobs.read_text(encoding="utf-8")
        self.assertIn("\topen\t", row)
        self.assertNotIn("note=dead-no-progress", row)

    def test_namespace_local_pid_collision_heartbeat_never_grants_signal_authority(self):
        self.jobs.write_text(self.jobs.read_text().replace(
            (
                f"pid={self.proc.pid},pid_start={self.proc_start},pgid={self.proc.pid},"
                f"pid_observer_ns={self.pid_namespace},"
            ),
            (
                f"pid={self.proc.pid},pid_start={self.proc_start},"
                "pid_scope=namespace-local,pid_observer_ns=pid:[inner],"
            ),
        ))
        # A worker's own heartbeat; the launcher's `launch` seed is not life.
        P.heartbeat(self.args(phase="tool", kind="tool", evidence="editing"), 1)
        first = P.watchdog(self.args(), 11)
        self.assertEqual(first["verdict"], "working")
        with mock.patch.object(P.os, "killpg") as killpg:
            state = P.watchdog(self.args(apply=True), 21)
        killpg.assert_not_called()
        self.assertEqual(state["action"], "no-progress")
        self.assertIsNone(self.proc.poll())
        self.assertIn("\topen\t", self.jobs.read_text())

    def test_namespace_bound_outer_identity_does_not_turn_stall_into_failure(self):
        self.jobs.write_text(self.jobs.read_text().replace(
            (
                f"pid={self.proc.pid},pid_start={self.proc_start},pgid={self.proc.pid},"
                f"pid_observer_ns={self.pid_namespace},"
            ),
            (
                f"pid=7,pid_start={self.proc_start},pid_scope=namespace-local,"
                "pid_observer_ns=pid:[inner],"
                f"pid_host={self.proc.pid},pid_host_start={self.proc_start},"
                f"pid_host_ns={self.pid_namespace},pid_host_proof=nspid-procfs-root-v1,"
                f"pgid={self.proc.pid},pgid_host={self.proc.pid},"
            ),
        ))
        P.heartbeat(self.args(), 0)
        P.watchdog(self.args(), 10)
        state = P.watchdog(self.args(apply=True), 20)
        self.assertIsNone(self.proc.poll())
        self.assertEqual(state["action"], "no-progress")
        self.assertNotIn("signalled_pid",state)
        self.assertNotIn("note=dead-no-progress", self.jobs.read_text())

    def test_pgid_change_during_adjacent_revalidation_sends_no_signal(self):
        P.heartbeat(self.args(), 0)
        P.watchdog(self.args(), 10)
        with mock.patch.object(
            P.os, "getpgid", side_effect=[self.proc.pid, self.proc.pid + 1]
        ), mock.patch.object(P.os, "killpg") as killpg:
            state = P.watchdog(self.args(apply=True), 20)
        killpg.assert_not_called()
        self.assertEqual(state["action"], "no-progress")
        self.assertNotIn("signalled_pid", state)
        self.assertIsNone(self.proc.poll())
        self.assertIn("\topen\t", self.jobs.read_text())

    def test_scoped_file_change_resets_quiet_counter(self):
        P.heartbeat(self.args(), 0)
        self.assertEqual(P.watchdog(self.args(), 10)["quiet_windows"], 1)
        (self.scope/"result.txt").write_text("durable result")
        state=P.watchdog(self.args(), 20)
        self.assertEqual(state["quiet_windows"],0)
        self.assertEqual(state["action"],"observe")

    def test_relative_glob_and_route_cycle_output_are_real_progress(self):
        cycle = self.base / "artifacts" / "plans" / "cycle"
        internal = cycle / "_internal"; internal.mkdir(parents=True)
        route = {"nodes": [{"id": "test", "outputs": ["plan.md"]}]}
        route_file = internal / "route.json"; route_file.write_text(__import__("json").dumps(route))
        text = self.jobs.read_text().replace(
            f"write_scope={self.scope}",
            f"write_scope=scope/**,artifact_root={self.base / 'artifacts'},route_file={route_file}",
        )
        self.jobs.write_text(text)
        P.heartbeat(self.args(), 0)
        self.assertEqual(P.watchdog(self.args(), 0)["quiet_windows"], 0)
        self.assertEqual(P.watchdog(self.args(), 10)["quiet_windows"], 1)
        (self.scope / "relative.txt").write_text("progress")
        self.assertEqual(P.watchdog(self.args(), 20)["quiet_windows"], 0)
        self.assertEqual(P.watchdog(self.args(), 30)["quiet_windows"], 1)
        (cycle / "plan.md").write_text("durable plan")
        self.assertEqual(P.watchdog(self.args(), 40)["quiet_windows"], 0)

    def test_delayed_capacity_line_closes_exact_attempt(self):
        P.heartbeat(self.args(), 0)
        P.watchdog(self.args(apply=True), 0)
        logs = self.base / "logs"; logs.mkdir(parents=True)
        (logs / "stage.codex.jsonl").write_text("Selected model is at capacity\n")
        state = P.watchdog(self.args(apply=True), 1)
        self.assertEqual(state["terminal_action"], "dead-capacity")
        self.proc.wait(timeout=3)
        self.assertIn("note=dead-capacity", self.jobs.read_text())

    def test_capacity_scan_is_bound_to_the_exact_attempt_log(self):
        logs = self.base / "logs"; logs.mkdir(parents=True)
        old_log = logs / "stage.att-old.codex.jsonl"
        exact_log = logs / "stage.att-current.codex.jsonl"
        old_log.write_text("Selected model is at capacity\n")
        exact_log.write_text("normal startup\n")
        self.jobs.write_text(self.jobs.read_text().replace(
            f"write_scope={self.scope}", f"write_scope={self.scope},log_file={exact_log}"))
        P.heartbeat(self.args(), 0)
        state = P.watchdog(self.args(apply=True), 0)
        self.assertEqual(state["action"], "observe")
        self.assertIn("\topen\t", self.jobs.read_text())

    def test_natural_process_exit_is_terminal_not_identity_failure(self):
        P.heartbeat(self.args(),0);self.proc.terminate();self.proc.wait(timeout=3)
        state=P.watchdog(self.args(),10)
        self.assertEqual(state["terminal_action"],"process-exited")
        self.assertNotIn("fail-closed",state["action"])

    def test_late_terminal_row_supersedes_cached_exit_after_watchdog_restart(self):
        P.heartbeat(self.args(), 0)
        self.proc.terminate(); self.proc.wait(timeout=3)
        self.assertEqual(P.watchdog(self.args(), 1)["terminal_action"], "process-exited")
        D.close_attempt_row_if(self.jobs, self.attempt, "completed-marker", lambda fields: True)
        restarted = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(restarted)
        state = restarted.watchdog(self.args(), 2)
        self.assertEqual(state["terminal_action"], "registry-terminal")

    def test_completed_row_precedes_stale_capacity_log_without_signalling(self):
        log = self.base / "stage.codex.jsonl"
        log.write_text("Selected model is at capacity\n")
        self.jobs.write_text(self.jobs.read_text().rstrip("\n") + f",log_file={log}\n")
        D.close_attempt_row_if(self.jobs, self.attempt, "completed-marker", lambda fields: True)
        with mock.patch.object(P, "signal_authoritative_process_group") as signal_group:
            state = P.watchdog(self.args(apply=True), 1)
        signal_group.assert_not_called()
        self.assertEqual(state["semantic_terminal_action"], "registry-terminal")
        self.assertEqual(state["action"], "draining")
        self.assertIn("note=completed-marker", self.jobs.read_text())

    def test_real_watchdog_exit_then_delayed_completion_never_retries(self):
        fallback_spec = importlib.util.spec_from_file_location(
            "fallback_exit_race", ROOT / "utilities/stage-dispatch-fallback.py"
        )
        fallback = importlib.util.module_from_spec(fallback_spec)
        fallback_spec.loader.exec_module(fallback)
        self.proc.terminate(); self.proc.wait(timeout=3)
        original_row = self.jobs.read_text()
        watchdog_path = P.state_paths(D.dispatch_state_root(self.jobs), self.attempt)[1]
        args = SimpleNamespace(jobs=self.jobs, progress_window_seconds=30,
                               watchdog_max_windows=2, direct_timeout=5)
        # Exercise the shared decision boundary with all three harness tags.
        # The worker and watchdog are real processes; only publication timing
        # is controlled here. This does not launch a model or mutate live jobs.
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.jobs.write_text(original_row.rstrip("\n") + f",harness={harness}\n")
                watchdog_path.unlink(missing_ok=True)
                stop = threading.Event()
                publication = {}

                def publish_after_exit():
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not stop.wait(0.01):
                        state = P.read_json(watchdog_path)
                        if state.get("terminal_action") == "process-exited":
                            publication["exit_observed_at"] = time.monotonic()
                            # Cairn's completion publication lag was ~0.95 s.
                            if stop.wait(0.95):
                                return
                            publication["closed"] = D.close_attempt_row_if(
                                self.jobs, self.attempt, "completed-marker",
                                lambda fields: fields[1] == "open",
                            )
                            publication["published_at"] = time.monotonic()
                            return

                publisher = threading.Thread(target=publish_after_exit)
                publisher.start()
                try:
                    state, fields = fallback.watch_launched_attempt(
                        args, {"route_id": "rt-1"}, {"id": "test"}, self.attempt, {}
                    )
                finally:
                    stop.set()
                    publisher.join(timeout=6)
                self.assertFalse(publisher.is_alive())
                self.assertTrue(publication.get("closed"), publication)
                self.assertGreaterEqual(
                    publication["published_at"] - publication["exit_observed_at"], 0.95
                )
                self.assertEqual(state, "terminal", fields)
                self.assertEqual(fields["note"], "completed-marker")
                self.assertEqual(len(self.jobs.read_text().splitlines()), 1)

    def test_registry_terminal_is_cached_but_withheld_while_process_drains(self):
        text = self.jobs.read_text().replace("\topen\t", "\tdone\t")
        self.jobs.write_text(text.rstrip("\n") + ",note=completed-marker\n")
        draining = P.watchdog(self.args(), 1)
        self.assertEqual(draining["action"], "draining")
        self.assertEqual(draining["semantic_terminal_action"], "registry-terminal")
        self.assertEqual(draining["terminal_action"], "")
        self.proc.terminate(); self.proc.wait(timeout=3)
        ready = P.watchdog(self.args(), 2)
        self.assertEqual(ready["terminal_action"], "registry-terminal")

    def test_exit_zero_blocked_sandbox_init_closes_exact_attempt(self):
        log = self.base / "stage.attempt.codex.jsonl"
        rows = [
            {"type": "turn.started"},
            {"type": "item.completed", "item": {
                "type": "command_execution", "exit_code": 1,
                "aggregated_output": (
                    "bwrap: Can't bind mount /bindfile123 on "
                    "/newroot/work/repo/.codex: Unable to mount source on "
                    "destination: No such file or directory\n"
                ),
            }},
            {"type": "item.completed", "item": {
                "type": "agent_message",
                "text": (
                    "artifact: -\nverdict: BLOCKED\n"
                    "blocker: Runtime sandbox cannot start commands."
                ),
            }},
            {"type": "turn.completed"},
        ]
        log.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        self.jobs.write_text(self.jobs.read_text().replace(
            f"write_scope={self.scope}",
            f"write_scope={self.scope},log_file={log}",
        ))
        P.heartbeat(self.args(), 0)
        self.proc.terminate()
        self.proc.wait(timeout=3)
        state = P.watchdog(self.args(apply=True), 10)
        self.assertEqual(state["terminal_action"], "dead-sandbox-init")
        row = self.jobs.read_text()
        self.assertNotIn("\topen\t", row)
        self.assertIn("note=dead-sandbox-init", row)

    def _review_fail_log(self, artifact):
        log = self.base / "stage.attempt.codex.jsonl"
        target = "-" if artifact is None else str(artifact)
        rows = [
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message",
                                                 "text": f"artifact: {target}\nverdict: FAIL\nblocker: 1 blocking finding"}},
            {"type": "turn.completed"},
        ]
        log.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        return log

    def _dead_path_note(self, *, worker_type, artifact):
        # OPERATIONS §5.10: the watchdog dead path is a post-hoc carrier and must
        # classify a finished review exactly like reconcile and the join do.
        root = self.base / ".agent_reports"; root.mkdir(exist_ok=True)
        review = None
        if artifact:
            review = root / "round_1.md"; review.write_text("## Plan Review Results\n1 blocking finding\n")
        log = self._review_fail_log(review)
        self.jobs.write_text(self.jobs.read_text().replace(
            f"write_scope={self.scope}",
            f"write_scope={self.scope},log_file={log},worker_type={worker_type},artifact_root={root}",
        ))
        with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_ROOT": str(root)}):
            P.heartbeat(self.args(), 0)
            self.proc.terminate()
            self.proc.wait(timeout=3)
            state = P.watchdog(self.args(apply=True), 10)
        row = self.jobs.read_text()
        self.assertNotIn("\topen\t", row)
        return state, D.parse_registry_metadata(row.strip().split("\t", 5)[5])

    def test_m2_watchdog_dead_path_books_a_finished_review_as_completed_review_blocking(self):
        state, meta = self._dead_path_note(worker_type="review", artifact=True)
        self.assertEqual(state["terminal_action"], "completed-review-blocking")
        self.assertEqual(meta.get("note"), "completed-review-blocking")
        self.assertTrue(meta.get("review_artifact_b64"))
        self.assertEqual(meta.get("failure_class"), "fail")          # verdict axis untouched
        self.assertEqual(meta.get("detected_by"), "progress-terminal-handoff")

    def test_m2_watchdog_dead_path_keeps_dead_worker_fail_for_stage(self):
        # Do not call setUp()/tearDown() manually inside one unittest method.
        # Doing so overwrote self.proc/self.tmp and leaked the original 60 s
        # process, which made later process-signal fixtures timing-dependent.
        state, meta = self._dead_path_note(worker_type="stage", artifact=True)
        self.assertEqual(state["terminal_action"], "dead-worker-fail")
        self.assertEqual(meta.get("note"), "dead-worker-fail")
        self.assertNotIn("review_artifact_b64", meta)

    def test_m2_watchdog_dead_path_keeps_artifactless_review_failed(self):
        state, meta = self._dead_path_note(worker_type="review", artifact=False)
        self.assertEqual(state["terminal_action"], "dead-worker-fail")
        self.assertEqual(meta.get("note"), "dead-worker-fail")
        self.assertNotIn("review_artifact_b64", meta)

    def test_codex_preflight_projects_stage_heartbeat(self):
        command=[str(ROOT/"adapters/codex/bin/preflight.sh"),"stage-heartbeat",
         "--attempt-id",self.attempt,"--route-id","rt-1","--route-node","test",
         "--jobs",str(self.jobs),"--agent-home",str(self.home),"--phase","analysis",
         "--kind","registry","--evidence","analysis-entered"]
        result=subprocess.run(command,text=True,capture_output=True,env={**os.environ,"AGENT_HOME":str(ROOT)})
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(P.inspect(self.args(),1)["classifier_source"],model.ATTEMPT_CLASSIFIER_SOURCE)



class OwnerHeartbeatTest(unittest.TestCase):
    """A depth-1 owner is not a route node: its row carries `owner_route_id` and no
    `route_id`/`route_node`, so the node comparison could never match and every
    owner heartbeat failed `progress-route-mismatch` — behind the read-only
    sandbox failure that hid it (2026-09-04, att-07b70e5a / att-ba545845)."""

    def _jobs(self, tmp, meta_extra):
        jobs = Path(tmp) / "jobs.log"
        meta = ",".join((
            "attempt_schema_version=2", "dispatch_depth=1", "transport=headless",
            "execution_surface=registered-headless", "registered_worker=1",
            "fallback_hop=same-harness-headless", "worker_type=owner",
            "unit=_kernel/owner", "attempt_id=att-owner1", *meta_extra,
        ))
        jobs.write_text("\t".join((
            "2026-09-04T00:00:00Z", "open", "repo", "wt", "slug", meta,
        )) + "\n", encoding="utf-8")
        return jobs

    def _args(self, jobs, node):
        return argparse.Namespace(
            jobs=jobs, attempt_id="att-owner1",
            route_id="rt-owner", route_node=node,
        )

    def test_owner_row_matches_on_owner_route_id_and_the_owner_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = self._jobs(tmp, ("owner_route_id=rt-owner",))
            row = P.require_row(self._args(jobs, "_owner"))
            self.assertEqual(row[1]["attempt_id"], "att-owner1")

    def test_owner_row_still_refuses_a_foreign_route_or_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = self._jobs(tmp, ("owner_route_id=rt-owner",))
            for node, route in (("execute", "rt-owner"), ("_owner", "rt-other")):
                args = self._args(jobs, node)
                args.route_id = route
                with self.assertRaises(P.DispatchContractError) as caught:
                    P.require_row(args)
                self.assertEqual(caught.exception.reason, "progress-route-mismatch")

    def test_a_route_node_row_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = self._jobs(tmp, ("route_id=rt-owner", "route_node=execute"))
            row = P.require_row(self._args(jobs, "execute"))
            self.assertEqual(row[1]["route_node"], "execute")
            with self.assertRaises(P.DispatchContractError):
                P.require_row(self._args(jobs, "_owner"))


if __name__ == "__main__": unittest.main()
