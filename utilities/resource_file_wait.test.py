#!/usr/bin/env python3
"""A registered file wait: the real registration and the real owner supervisors, with a fake model."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import json
from pathlib import Path
import shlex
import signal
import subprocess
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


STEPS = load("file_wait_steps_fixture", "human_run_step_command.test.py")
SEQUENCE = load("file_wait_sequence_fixture", "resource_sequence.test.py")
import dispatch_contract as DC  # noqa: E402
import dispatch_owner_input as INPUT  # noqa: E402
import dispatch_resource_wait as WAIT  # noqa: E402
import resource_file_wait as FILE_WAIT  # noqa: E402
import resource_run_registry as RR  # noqa: E402
import route_parent_close as CLOSE  # noqa: E402
import worker_bootstrap as WB  # noqa: E402

SESSION = "11111111-2222-4333-8444-555555555555"
# The owner's process: the real supervisor `main()` of one harness. Only the model is fake: each turn
# is written to the trace, runs the turn's planned command as the owner's tool would, and says its text.
DRIVER = textwrap.dedent('''
    import importlib.util, io, json, os, subprocess, sys, time
    from unittest import mock
    harness, trace, plan_file, utilities = sys.argv[1:5]
    argv = sys.argv[5:]
    sys.path.insert(0, utilities)
    name = "codex-app-server-supervisor.py" if harness == "codex" else "claude-session-supervisor.py"
    spec = importlib.util.spec_from_file_location("driven_supervisor", os.path.join(utilities, name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    import dispatch_contract as DC, dispatch_resource_wait as WAIT, resource_file_wait as FILE_WAIT
    FILE_WAIT.LOOK_SECONDS = 0.3
    WAIT.wait.__kwdefaults__["sleep"] = lambda seconds: time.sleep(min(seconds, 0.05))
    jobs, attempt = os.environ["AGENT_DISPATCH_JOBS"], os.environ["AGENT_DISPATCH_ATTEMPT_ID"]
    while f"pid={os.getpid()}," not in open(jobs, encoding="utf-8").read():
        time.sleep(0.02)
    turns = 0

    def model(prompt):
        global turns
        plan = json.load(open(plan_file, encoding="utf-8"))
        step = plan[min(turns, len(plan) - 1)]
        turns += 1
        said = {"pid": os.getpid(), "prompt": prompt}
        if step.get("run"):
            done = subprocess.run(step["run"], text=True, capture_output=True, env={
                **os.environ, "AGENT_DISPATCH_COMPLETION_MODE": "supervised",
                "AGENT_DISPATCH_COMPLETION_STATE_FILE": argv[argv.index("--state-file") + 1]})
            said.update(code=done.returncode, out=done.stdout, err=done.stderr)
        with open(trace, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(said) + "\\n")
        return step["say"]

    def claude_turn(args, session, prompt, *, owner_input=None, **_):
        if harness == "opencode":
            from opencode_session_runtime import bind_session
            bind_session(args, "ses_fixture")
            owner_input.bind_initial_thread("ses_fixture")
        return {"type": "result", "subtype": "success", "is_error": False, "result": model(prompt)}, 0

    patches = [mock.patch.object(module, "reconcile", return_value=True)]
    if harness == "codex":
        app = mock.Mock()
        app.request.side_effect = lambda method, params=None: {"thread": {"id": "codex-fixture-thread"}}
        patches += [mock.patch.object(module, "AppServer", return_value=app),
                    mock.patch("foreground_activity.owner_turn_activity", return_value=None),
                    mock.patch.object(module, "run_turn", side_effect=lambda server, *, prompt, **_: (model(prompt), {}))]
    else:
        argv += ["--runtime-harness", harness, "--turn-transport", "resume-process"]
        patches.append(mock.patch.object(module, "run_turn", side_effect=claude_turn))
    sys.stdin = io.StringIO("initial assignment")
    for patch in patches:
        patch.start()
    raise SystemExit(module.main(argv))
''')
WAITING = "runtime_wait: registered-children"
DONE = "artifact: -\nverdict: PASS\nblocker: none"
RECEIPT = "Runtime resource receipt"


class OwnerLoop(unittest.TestCase):
    """One eval route, its registered owner row, and that owner's supervisor as its own process."""
    evidence = STEPS.HumanRunStepCommandTest.evidence
    publish = STEPS.HumanRunStepCommandTest.publish
    compose_graph = STEPS.HumanRunStepCommandTest.compose_graph

    def setUp(self):
        STEPS.HumanRunStepCommandTest.setUp(self)
        self.route, self.path = self.compose_graph("eval-spec,eval-smoke,eval-run,metrics,report", "file-wait")
        self.path = Path(self.path)
        self.attempt = STEPS.unique_attempt_id("att-file-wait")
        self.trace, self.plan, self.driver = (self.base / n for n in ("trace.jsonl", "plan.json", "driver.py"))
        self.driver.write_text(DRIVER)
        self.checkpoint = self.base / "ckpt" / "epoch20.pt"
        self.checkpoint.parent.mkdir()
        self.sidecar = Path(str(self.checkpoint) + ".sha256")
        self.registry = Path(self.output) / "resource-runs.json"
        self.processes = []
        self.addCleanup(self.stop_all)

    def one_shot_route(self):
        self.route, self.path = self.publish(STEPS.R.compose_route(
            capability="autopilot-lab", capability_mode="eval", shape="solo", graph=None, intensity="quick",
            slug="file-wait-alone", cwd=self.repo, artifact_root=self.art, spec_read="fixture", frameless=True,
            campaign_key="file-wait-alone", dispatch_evidence=self.evidence("claude"),
            registered_headless_evidence={"candidates": [
                {"harness": h, "transport": "headless", "surface": "registered-headless", "status": "supported",
                 "probe_source": "fixture", "probe_time": "2026-07-20T00:00:00Z"} for h in ("codex", "claude")]}), True)
        self.path = Path(self.path)
        self.registry = Path(self.output) / "resource-runs.json"

    def stop_all(self):
        for process in self.processes:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
            process.stdout.close()

    def command(self, *files, extra=()):
        """The very command the owner's Route steps print, with its places filled in."""
        node = next(n for n in self.route["nodes"] if FILE_WAIT.offered(self.route, n))
        line = WB.file_wait_step(self.route, self.path, node)
        argv = shlex.split(next(part for part in line.split("`") if "await-files" in part))
        argv = argv[:argv.index("--producer")]
        return [sys.executable, *argv[1:], *extra, *map(str, files)]

    def owner_row(self, harness, attempt):
        lease = DC.supervisor_lease_path(self.jobs, attempt)
        # An owner launched on its route's own node has no launch binding: its row names the route and the node.
        alone = [node["id"] for node in self.route["nodes"]] == ["one-shot"]
        launched_for = ({"route_file": str(self.path), "route_node": "one-shot"} if alone else {
            "owner_route_file": str(self.path), "owner_route_id": self.route["route_id"],
            "owner_route_hash": self.route["route_hash"]})
        metadata = {
            "attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "worker_type": "owner", "unit": "_kernel/owner",
            "harness": harness, "runtime_sandbox": "workspace-write",
            "completion_delivery": "app-server-supervised" if harness == "codex" else "session-resume-supervised",
            "supervisor_lease": DC.SUPERVISOR_LEASE_KIND, "supervisor_lease_file": str(lease),
            "supervisor_lease_nonce": "d" * 64, "attempt_id": attempt, "pid": "0", "pid_start": "0",
            **launched_for, "artifact_root": str(self.art),
            "route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
            "parent_sid": "fixture-parent-session", "capability": self.route["capability"],
            "capability_mode": self.route["capability_mode"], "intensity": self.route["effective_intensity"]}
        with self.jobs.open("a", encoding="utf-8") as stream:
            stream.write("\t".join(["2026-12-29T00:00:00Z", "open", str(self.repo), str(self.repo), "fixture-owner",
                                    ",".join(f"{k}={v}" for k, v in metadata.items())]) + "\n")

    def start(self, harness="claude", plan=None, attempt=None):
        """The owner's supervisor, recorded as the attempt's process the way its launcher does."""
        attempt = attempt or self.attempt
        if plan is not None:
            self.plan.write_text(json.dumps(plan))
        if attempt not in self.jobs.read_text():
            self.owner_row(harness, attempt)
        state = self.jobs.parent / "supervisor-state" / (attempt + ".json")
        argv = ["--worktree", str(self.repo), "--jobs", str(self.jobs), "--parent-attempt-id", attempt,
                "--state-file", str(state), "--lease-file", str(DC.supervisor_lease_path(self.jobs, attempt)),
                "--route-file", str(self.path), "--route-id", self.route["route_id"],
                "--route-hash", self.route["route_hash"], "--join-timeout", "5", "--join-interval", "0.02",
                *(["--sandbox", "workspace-write"] if harness == "codex" else [])]
        process = subprocess.Popen(
            [sys.executable, str(self.driver), harness, str(self.trace), str(self.plan), str(HERE), *argv],
            env={**self.env, "AGENT_DISPATCH_ATTEMPT_ID": attempt, "AGENT_OWNER_ROUTE_FILE": str(self.path)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True)
        self.processes.append(process)
        identity = RR.launched_identity(process)
        lines = self.jobs.read_text().splitlines()
        for index, line in enumerate(lines):
            fields = line.split("\t")
            metadata = DC.parse_registry_metadata(fields[5])
            if metadata.get("attempt_id") == attempt:
                if metadata["pid"] not in {"0", str(identity["pid"])}:
                    metadata["owner_identity_lineage"] = f"{metadata['pid']}:{metadata['pid_start']}"
                metadata.update(pid=str(identity["pid"]), pid_start=identity["starttime"])
                fields[5] = ",".join(f"{k}={v}" for k, v in metadata.items())
                lines[index] = "\t".join(fields)
        pending = self.jobs.with_name("jobs.next")
        pending.write_text("\n".join(lines) + "\n")
        os.replace(pending, self.jobs)
        return process

    def turns(self):
        return [json.loads(line) for line in self.trace.read_text().splitlines()] if self.trace.exists() else []

    def woken(self):
        return [turn["prompt"] for turn in self.turns() if RECEIPT in turn["prompt"]]

    def until(self, condition, what, seconds=30):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            for process in self.processes[-1:]:
                if process.poll() not in (None, 0, -signal.SIGKILL):
                    self.fail(f"supervisor ended {process.returncode}: {process.stdout.read()[-3000:]}")
            time.sleep(0.05)
        self.fail(f"not seen in {seconds} s: {what}; turns={self.turns()}; registry="
                  + (self.registry.read_text() if self.registry.exists() else "-"))

    def wait_row(self):
        runs = json.loads(self.registry.read_text())["runs"] if self.registry.exists() else {}
        return next((row for row in runs.values() if FILE_WAIT.is_wait(row)), None)

    def parked(self):
        """The owner's turn is over and its supervisor is the one looking."""
        self.until(lambda: self.turns() and (self.wait_row() or {}).get("watched_by"), "the parked wait")
        first = self.turns()[0]
        self.assertEqual(first["code"], 0, first)
        return json.loads(first["out"])

    def finish(self):
        self.assertEqual(self.processes[-1].wait(timeout=20), 0, self.processes[-1].stdout.read()[-3000:])

    def register_plan(self, *files, extra=(), then=DONE):
        return [{"run": self.command(*files, extra=extra), "say": WAITING}, {"say": then}]


class FileWaitTest(OwnerLoop):
    def _files_come_out(self, harness):
        self.start(harness, self.register_plan(self.checkpoint, self.sidecar))
        receipt = self.parked()
        self.assertEqual((receipt["state"], receipt["required_action"]), ("waiting", "yield-owner-turn"))
        row = self.wait_row()
        self.assertEqual(row["wait_files"], [str(self.checkpoint), str(self.sidecar)])
        # Nothing runs, nothing is held, and no model turn is spent while it waits.
        self.assertFalse({"pid", "gpu_lease", "launch_request", "resource_operation"} & set(row))
        self.assertFalse(list(self.base.glob("**/gpu-leases/*.json")))
        self.assertEqual(RR.classify_identity(row)[0], "working")
        # One of the two files is not enough.
        self.checkpoint.write_bytes(b"weights")
        time.sleep(1.5)
        self.assertEqual(len(self.turns()), 1)
        self.sidecar.write_text("digest\n")
        self.until(self.woken, "the wake")
        self.finish()
        prompt = self.woken()[0]
        self.assertEqual(len(self.turns()), 2)
        self.assertIn("The files you waited for are out.", prompt)
        self.assertIn(f"{self.checkpoint} — 7 bytes, written ", prompt)
        self.assertIn(f"start eval-smoke with `{WB.route_start_command(self.path, 'eval-smoke')}`", prompt)
        self.assertIn("eval-smoke is not complete", prompt)
        # The end of the wait settles no stage and leaves nothing that starts one.
        ledger = WAIT.supervisor().ledger_for(self.route, str(self.jobs))
        self.assertEqual((ledger.state()["nodes"], ledger.claims()), ({}, {}))
        self.assertTrue(self.wait_row()["told_at"])

    def test_files_come_out_claude(self):
        self._files_come_out("claude")

    def test_files_come_out_codex(self):
        self._files_come_out("codex")

    def test_files_come_out_opencode(self):
        self._files_come_out("opencode")

    def test_a_file_still_being_written_does_not_wake(self):
        self.start(plan=self.register_plan(self.checkpoint))
        self.parked()
        stop = threading.Event()

        def write():
            with self.checkpoint.open("ab", buffering=0) as stream:
                while not stop.wait(0.05):
                    stream.write(b"block")
        writer = threading.Thread(target=write)
        writer.start()
        try:
            time.sleep(2)
            self.assertEqual(self.woken(), [])
        finally:
            stop.set()
            writer.join()
        self.until(self.woken, "the wake after the last write")
        self.finish()
        self.assertIn(f"{self.checkpoint.stat().st_size} bytes", self.woken()[0])

    def test_an_empty_file_is_not_out(self):
        self.start(plan=self.register_plan(self.checkpoint))
        self.parked()
        self.checkpoint.touch()
        time.sleep(1.5)
        self.assertEqual(self.woken(), [])

    def compute_run(self, run_id):
        """A real `compute-hosts` run record, whose end is its `exit_code` file."""
        root = self.base / "compute-runs"
        directory = root / run_id
        directory.mkdir(parents=True)
        (directory / "meta.json").write_text(json.dumps({"run_id": run_id}))
        config = self.base / "compute-hosts.yaml"
        config.write_text(f"schema_version: 1\nrun_root: {root}\nhosts:\n  remote:\n    ssh_host: fixture-remote\n")
        self.env["COMPUTE_HOSTS_CONFIG"] = os.environ["COMPUTE_HOSTS_CONFIG"] = str(config)
        return directory

    def test_the_producing_run_ending_without_the_files_wakes_at_once(self):
        run = self.compute_run("cnn-train-1")
        self.start(plan=self.register_plan(self.checkpoint, self.sidecar, extra=("--producer", "cnn-train-1")))
        self.assertEqual(self.parked()["producer_state"], "running")
        self.checkpoint.write_bytes(b"weights")
        time.sleep(1.5)
        self.assertEqual(self.woken(), [], "a running producer is waited for")
        (run / "exit_code").write_text("1\n")
        self.until(self.woken, "the wake at the producer's end")
        self.finish()
        prompt = self.woken()[0]
        self.assertIn("The run that makes the files (cnn-train-1) ended and they are not all there.", prompt)
        self.assertIn(f"{self.sidecar} — not there", prompt)
        self.assertIn("Do not go on with eval-smoke as if they were there.", prompt)
        self.assertNotIn("stage-dispatch-fallback", prompt)
        self.assertEqual(self.wait_row()["failure_class"], FILE_WAIT.PRODUCER_ENDED)

    def test_the_producing_run_ending_with_the_files_is_an_ordinary_arrival(self):
        run = self.compute_run("cnn-train-2")
        self.start(plan=self.register_plan(self.checkpoint, extra=("--producer", "cnn-train-2")))
        self.parked()
        self.checkpoint.write_bytes(b"weights")
        (run / "exit_code").write_text("0\n")
        self.until(self.woken, "the wake")
        self.assertIn("The files you waited for are out.", self.woken()[0])

    def test_the_limit_wakes_once(self):
        self.start(plan=self.register_plan(self.checkpoint, extra=("--hours", "0.0006")))
        self.parked()
        self.until(self.woken, "the wake at the limit")
        self.finish()
        self.assertEqual(len(self.woken()), 1)
        self.assertIn("The wait's limit passed", self.woken()[0])
        self.assertEqual(self.wait_row()["failure_class"], FILE_WAIT.EXPIRED)

    def test_files_already_out_are_answered_without_a_wait(self):
        self.checkpoint.write_bytes(b"weights")
        os.utime(self.checkpoint, (time.time() - 3600,) * 2)
        self.start(plan=[{"run": self.command(self.checkpoint), "say": DONE}])
        self.finish()
        answer = json.loads(self.turns()[0]["out"])
        self.assertEqual((answer["state"], answer["waiting"]), ("files-out", False))
        self.assertIn(WB.route_start_command(self.path, "eval-smoke"), answer["next_step"])
        self.assertEqual((len(self.turns()), self.registry.exists()), (1, False))

    def test_the_same_registration_twice_is_one_wait(self):
        twice = shlex.join(self.command(self.checkpoint))
        again = shlex.join(self.command(self.checkpoint, self.checkpoint, extra=("--producer", "later-known")))
        self.start(plan=[{"run": ["/bin/sh", "-c", f"{twice} && {again}"], "say": WAITING}, {"say": DONE}])
        self.until(lambda: (self.wait_row() or {}).get("watched_by"), "the parked wait")
        first, second = (json.loads(line) for line in self.turns()[0]["out"].splitlines())
        self.assertEqual((first["run_id"], first["repeated"], second["repeated"]), (second["run_id"], False, True))
        self.assertEqual(len(json.loads(self.registry.read_text())["runs"]), 1)
        self.assertEqual(self.wait_row()["producer"], "later-known")
        self.checkpoint.write_bytes(b"weights")
        self.until(self.woken, "the wake")
        self.finish()
        self.assertEqual(len(self.woken()), 1)

    def _supervisor_dies_and_returns(self, harness):
        self.start(harness, self.register_plan(self.checkpoint))
        self.parked()
        first = self.processes[-1]
        os.killpg(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        self.assertEqual(RR.classify_identity(self.wait_row())[0], "exited")
        self.checkpoint.write_bytes(b"weights")
        # The restarted supervisor resumes the same session on its next turn, not the assignment.
        self.start(harness, [{"say": DONE}])
        self.until(self.woken, "the wake after the restart")
        self.finish()
        self.assertEqual([RECEIPT in turn["prompt"] for turn in self.turns()], [False, True])

    def test_a_restarted_supervisor_wakes_the_same_owner_once_claude(self):
        self._supervisor_dies_and_returns("claude")

    def test_a_restarted_supervisor_wakes_the_same_owner_once_codex(self):
        self._supervisor_dies_and_returns("codex")

    def test_a_restarted_supervisor_wakes_the_same_owner_once_opencode(self):
        self._supervisor_dies_and_returns("opencode")

    def replace_owner(self):
        """The dead owner's ordinary replacement claim and row (`dispatch_replacement`)."""
        with mock.patch.object(SEQUENCE.DC, "hold_supervisor_lease", return_value=contextlib.nullcontext()), \
                mock.patch.object(INPUT, "OwnerInput", return_value=mock.Mock()):
            return SEQUENCE.ResourceSequenceTest.launched_replacement_owner(
                self, self.route, self.jobs, self.attempt)[0]

    def test_a_replaced_owner_is_woken_once_and_a_later_one_not_again(self):
        self._replaced_owner_is_woken_once()

    def test_a_replaced_owner_who_works_alone_is_woken_the_same_way(self):
        self.one_shot_route()
        self._replaced_owner_is_woken_once()

    def _replaced_owner_is_woken_once(self):
        self.start(plan=self.register_plan(self.checkpoint))
        self.parked()
        os.killpg(self.processes[-1].pid, signal.SIGKILL)
        self.processes[-1].wait(timeout=10)
        first, self.attempt = self.attempt, self.replace_owner()
        self.start(plan=[{"say": WAITING}, {"say": DONE}])
        self.until(lambda: len(self.turns()) == 2 and str(self.processes[-1].pid)
                   == str(self.wait_row()["watched_by"]["pid"]), "the new owner's own watch")
        self.checkpoint.write_bytes(b"weights")
        self.until(self.woken, "the new owner's wake")
        self.finish()
        self.assertEqual((len(self.turns()), len(self.woken())), (3, 1))
        self.assertNotEqual(first, self.attempt)
        # The record says the end was told, so nobody who follows is woken for it again.
        self.assertEqual(FILE_WAIT.held(self.route, self.jobs, owner_attempt_id=self.attempt,
                                        session_id="anything"), [])

    def test_an_unrelated_new_owner_that_registers_again_is_the_one_woken(self):
        self.start(plan=self.register_plan(self.checkpoint))
        self.parked()
        os.killpg(self.processes[-1].pid, signal.SIGKILL)
        self.processes[-1].wait(timeout=10)
        # That owner's row simply ended: no replacement claim leads from it to the next one.
        self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tkilled\t"))
        # Its limit has passed too; the new owner's wait has its own.
        FILE_WAIT._update(self.registry, self.wait_row()["run_id"], lambda row: row.update(wait_until=1.0))
        first, self.attempt = self.attempt, STEPS.unique_attempt_id("att-file-wait-next")
        self.start(plan=self.register_plan(self.checkpoint))
        self.until(lambda: (self.wait_row()["parent_attempt_id"], self.wait_row()["watched_by"]["pid"])
                   == (self.attempt, self.processes[-1].pid), "the new owner's own watch")
        self.assertTrue(json.loads(self.turns()[1]["out"])["repeated"])
        self.assertGreater(self.wait_row()["wait_until"], time.time() + 86400)
        self.checkpoint.write_bytes(b"weights")
        self.until(self.woken, "the new owner's wake")
        self.finish()
        self.assertEqual((len(self.woken()), len(json.loads(self.registry.read_text())["runs"])), (1, 1))
        self.assertNotEqual(first, self.attempt)

    def test_closing_the_route_ends_the_wait_without_a_wake(self):
        self._closing_ends_the_wait(stop_resources=False)

    def test_closing_the_route_with_its_runs_ends_the_wait_too(self):
        self._closing_ends_the_wait(stop_resources=True)

    def _closing_ends_the_wait(self, *, stop_resources):
        self.start(plan=self.register_plan(self.checkpoint))
        self.parked()
        reaper = threading.Thread(target=self.processes[-1].wait)
        reaper.start()  # the closer watches this test's own child go
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "fixture-parent-session"}):
            outcome = CLOSE.close(self.route, self.path, jobs=self.jobs, summary="fixture close",
                                  stop_resources=stop_resources)
        reaper.join(timeout=10)
        self.assertEqual(outcome["state"], "cancelled", outcome)
        row = self.wait_row()
        self.assertEqual((row["status"], row["failure_class"]), ("failed", FILE_WAIT.CANCELLED))
        self.assertEqual(RR.classify_identity(row)[0], "exited")
        self.checkpoint.write_bytes(b"weights")
        time.sleep(1)
        self.assertEqual((self.woken(), len(self.turns())), ([], 1))

    def test_the_owner_can_end_its_own_wait(self):
        register = shlex.join(self.command(self.checkpoint))
        stop = (f"{register} > {self.base}/r.json && $({sys.executable} -c \"import json; "
                f"print(json.load(open('{self.base}/r.json'))['stop_command'])\")")
        self.start(plan=[{"run": ["/bin/sh", "-c", stop], "say": DONE}])
        self.finish()
        self.assertEqual(self.turns()[0]["code"], 0, self.turns()[0])
        self.assertEqual((len(self.turns()), self.wait_row()["failure_class"]), (1, FILE_WAIT.CANCELLED))

    def test_an_evaluation_its_owner_makes_alone_waits_the_same_way(self):
        self.one_shot_route()
        args = SimpleNamespace(worker_type="owner", route_file=str(self.path), route_node=None)
        line = next(line for line in WB.owner_route_steps_prompt(
            args, {"AGENT_ARTIFACT_OUTPUT_DIR": self.output}).splitlines() if "await-files" in line)
        self.assertTrue(line.startswith("Before one-shot: "), line)
        self.assertIn("do not end the work or watch for it yourself", line)
        # A restarted Codex owner can only return to a thread that was kept.
        self.assertTrue(WAIT.durable_native_session(args))
        self.start("codex", self.register_plan(self.checkpoint))
        self.parked()
        # An hour on it is still the owner's work, whose row names only its own route: nobody is asked to look at it.
        import dispatch_supervision
        seen = dispatch_supervision.update_attempt_stall_observation(
            self.jobs, self.attempt, persist=False, now=time.time() + 3600)
        self.assertEqual((seen["state"], seen["reason"]), ("active", "supervised-owner-parked"))
        self.checkpoint.write_bytes(b"weights")
        self.until(self.woken, "the wake")
        self.finish()
        self.assertIn("Next: go on with one-shot yourself.", self.woken()[0])

    def test_a_resource_run_or_an_endless_limit_is_refused_without_a_record(self):
        for wrong, said in ((("--node", "eval-run"), "name that smoke stage"), (("--hours", "nan"), "above 0"),
                            (("--hours", "-1"), "above 0"), (("--node", "nowhere"), "no stage of this route")):
            with self.subTest(wrong=wrong):
                done = subprocess.run(self.command(self.checkpoint, extra=wrong), env=self.env, text=True,
                                      capture_output=True)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(said, done.stderr)
                self.assertFalse(self.registry.exists())

    def test_a_caller_nobody_supervises_is_refused_without_a_record(self):
        done = subprocess.run(self.command(self.checkpoint), env=self.env, text=True, capture_output=True)
        self.assertEqual(done.returncode, 65)
        self.assertIn("only a supervised route owner can be woken", done.stderr)
        self.assertFalse(self.registry.exists())


class FileWaitRecordTest(OwnerLoop):
    """What the other readers of the run registry make of a wait."""

    def row(self, **changes):
        return {"run_id": "wait-eval-smoke-1", "resource_policy": RR.FILE_WAIT_POLICY, "status": "running",
                "node": "eval-smoke", "route": str(self.path), "route_id": self.route["route_id"],
                "jobs": str(self.jobs), "cwd": str(self.repo), "wait_files": [str(self.checkpoint), str(self.sidecar)],
                "parent_attempt_id": self.attempt, "started_at": time.time() - 60,
                "wait_until": time.time() + 60, "producer": None, **changes}

    def write(self, row):
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(json.dumps({"schema_version": 1, "runs": {row["run_id"]: row}}))
        return row

    def test_no_observer_settles_a_wait_as_a_lost_process(self):
        row = self.write(self.row(watched_by={"pid": 999999999, "starttime": "1", "command_hash": "0",
                                              "pid_namespace": os.readlink("/proc/self/ns/pid")}))
        self.assertEqual(RR.classify_identity(row)[0], "exited")
        runner = WAIT.supervisor().runner()
        self.assertEqual(runner.settle(self.registry, row["run_id"], row), (row, False))
        self.assertEqual(self.wait_row(), row)

    def test_fleet_shows_what_the_owner_waits_for_on_the_existing_row(self):
        sys.path.insert(0, str(HERE.parent))
        from tools.fleet import render
        from tools.fleet.model import ResourceJob
        item = RR.normalize_run("wait-eval-smoke-1", self.write(self.row()), self.registry)
        self.assertEqual((item["liveness"], item["wait_files"][0]), ("working", str(self.checkpoint)))
        child = ResourceJob(**item, project="p")
        owner = SimpleNamespace(resource_children=[child], resource_wait=None, liveness="idle", summary=None,
                                state_evidence={"inputs": {"observed_liveness": {"state": "parked-supervised"}}})
        self.assertEqual(render._resource_now_text(owner), "eval smoke waits for epoch20.pt +1 · 1m")
        rows = ["".join(part[0] for part in line) for line in render._resource_child_rows(owner, term_width=100)]
        self.assertEqual(len(rows), 1)
        self.assertIn("resource eval smoke waits for epoch20.pt +1", rows[0])

    def test_a_pointer_whose_registration_never_landed_is_no_wait(self):
        ledger = WAIT.supervisor().ledger_for(self.route, str(self.jobs))
        FILE_WAIT._point(ledger, {"node": "eval-smoke", "predecessor_kind": "resource",
                                  "predecessor_id": "wait-lost", "resource_registry": str(self.registry)})
        held = lambda: FILE_WAIT.held(self.route, self.jobs, owner_attempt_id=self.attempt,  # noqa: E731
                                      session_id=SESSION)
        self.assertEqual(held(), [])
        # Unreadable is not absent: that is looked at again.
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text("{")
        with self.assertRaises(WAIT.HolderUnobserved):
            held()

    def test_closing_a_route_whose_owner_already_ended_ends_its_wait(self):
        self.owner_row("claude", self.attempt)
        self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t").replace(
            "worker_type=owner", "worker_type=owner,note=dead-exact-pid,failure_class=runtime"))
        row = self.write(self.row())
        FILE_WAIT._point(WAIT.supervisor().ledger_for(self.route, str(self.jobs)), {
            "node": "eval-smoke", "predecessor_kind": "resource", "predecessor_id": row["run_id"],
            "resource_registry": str(self.registry)})
        CLOSE.finish_ended_owner_close(self.route, {"summary": "owner-pin-handoff"}, jobs=self.jobs)
        self.assertEqual(self.wait_row()["status"], "running", "a handoff's successor goes on waiting")
        CLOSE.finish_ended_owner_close(self.route, {"reason": "fixture"}, jobs=self.jobs)
        self.assertEqual(self.wait_row()["failure_class"], FILE_WAIT.CANCELLED)

    def test_an_owner_waiting_for_files_is_working_not_stalled(self):
        import dispatch_supervision
        self.owner_row("claude", self.attempt)
        row = self.write(self.row())
        ledger = WAIT.supervisor().ledger_for(self.route, str(self.jobs))
        FILE_WAIT._point(ledger, {"node": "eval-smoke", "predecessor_kind": "resource",
                                  "predecessor_id": row["run_id"], "resource_registry": str(self.registry)})
        metadata = dispatch_supervision._rows(self.jobs, {self.attempt})[self.attempt][1]
        self.assertTrue(dispatch_supervision._owner_resource_working(self.jobs, self.attempt, metadata))
        self.write(self.row(status="succeeded"))
        self.assertFalse(dispatch_supervision._owner_resource_working(self.jobs, self.attempt, metadata))

    def test_the_files_wake_an_owner_that_also_waits_on_a_model_child(self):
        import session_supervisor_decisions as DECISIONS
        self.owner_row("claude", self.attempt)
        owner = {"parent_attempt_id": self.attempt, "session_id": SESSION, "jobs": str(self.jobs),
                 "route_id": self.route["route_id"], "route_hash": self.route["route_hash"]}
        row = self.write(self.row(owner_wait=owner, wait_files=[str(self.checkpoint)]))
        FILE_WAIT._point(WAIT.supervisor().ledger_for(self.route, str(self.jobs)), {
            "node": "eval-smoke", "predecessor_kind": "resource", "predecessor_id": row["run_id"],
            "resource_registry": str(self.registry)})
        state = self.jobs.parent / "supervisor-state" / (self.attempt + ".json")
        WAIT.JOIN.write_supervisor_state(state, self.attempt, set(), phase="parked")
        args = SimpleNamespace(jobs=str(self.jobs), parent_attempt_id=self.attempt, route_file=str(self.path),
                               route_id=self.route["route_id"], route_hash=self.route["route_hash"], join_timeout=60)
        control = SimpleNamespace(thread_id=SESSION, pending=lambda: False)
        joins = []

        def join(_args, attempts):
            joins.append(attempts)
            if len(joins) == 2:
                self.checkpoint.write_bytes(b"weights")
            self.assertLess(len(joins), 9, "the wait was never answered")
            return {"state": "timeout"}
        with mock.patch.object(FILE_WAIT, "LOOK_SECONDS", 0), \
                self.assertRaises(DECISIONS.ResourceAttentionReady) as ready:
            DECISIONS.join_with_resource_attention(args, state, control, set(), join)({"att-child"})
        self.assertIn("The files you waited for are out.", ready.exception.prompt)
        self.assertEqual(len(joins), 3)  # missing, first seen, seen unchanged

    def test_a_producer_whose_state_cannot_be_read_is_waited_for(self):
        self.assertEqual([FILE_WAIT.producer_state(run) for run in (None, "no-such-run")], ["unknown"] * 2)

    def test_a_resource_run_producer_ends_with_its_own_record(self):
        run = {"run_id": "full-run-1", "status": "running", "pid": 999999999, "starttime": "1", "command_hash": "0"}
        self.write({**run, "pid": os.getpid(), **{k: RR.proc_identity(os.getpid())[k] for k in RR.IDENTITY_KEYS}})
        RR.register_registry(self.registry)
        self.assertEqual(FILE_WAIT.producer_state("full-run-1"), "running")
        self.write({**run, "status": "failed", "exit_code": 1})
        self.assertEqual(FILE_WAIT.producer_state("full-run-1"), "ended")

    def test_the_route_steps_tell_it_once_right_before_the_smoke_stage(self):
        args = SimpleNamespace(worker_type="owner", route_file=str(self.path), route_node=None)
        lines = WB.owner_route_steps_prompt(args, {"AGENT_ARTIFACT_OUTPUT_DIR": self.output}).splitlines()
        at = [index for index, line in enumerate(lines) if "await-files" in line]
        self.assertEqual(len(at), 1)
        self.assertTrue(lines[at[0]].startswith("Before eval-smoke: "))
        self.assertIn("do not start eval-smoke or any worker for it", lines[at[0]])
        self.assertTrue(lines[at[0] + 1].startswith("2. eval-smoke "), lines[at[0] + 1])

    def test_an_evaluation_owner_has_the_runner_ready_before_it_waits_and_before_it_starts_the_smoke(self):
        """No stage of an eval graph writes the runner. An owner told only to wait, then only to start, sent a
        smoke worker that found no runner and ended BLOCKED within a minute."""
        smoke = next(n for n in self.route["nodes"] if n["id"] == "eval-smoke")
        line = WB.file_wait_step(self.route, self.path, smoke)
        self.assertLess(line.index("the evaluation runner"), line.index("await-files"))
        said = FILE_WAIT.next_step(self.route, self.path, "eval-smoke")
        self.assertLess(said.index("the evaluation runner"), said.index("start eval-smoke with"))
        # A setup smoke follows the scaffold stage that writes its runner: its words stay as they were.
        setup = {**smoke, "id": "smoke", "inputs": ["experiment-scaffold", "config"]}
        self.assertTrue(WB.file_wait_step(self.route, self.path, setup).startswith("Before smoke: if a file it needs"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
