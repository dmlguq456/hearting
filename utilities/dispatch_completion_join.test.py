#!/usr/bin/env python3

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import base64
import contextlib
import hashlib
import importlib.util
import io
import inspect
import json
import os
os.environ.setdefault("HEARTING_CAPACITY_PROBE_CLI", os.devnull)  # never ask a real Claude login
import re
import shlex
import signal
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import typing
import unittest
from types import SimpleNamespace
from unittest import mock
import sys


HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "dispatch_completion_join", HERE / "dispatch_completion_join.py"
)
JOIN = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = JOIN
SPEC.loader.exec_module(JOIN)
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))
from fixture_processes import NativeSession, unique_attempt_id  # noqa: E402
import dispatch_contract as D  # noqa: E402
import dispatch_contract_delivery as DELIVERY  # noqa: E402
import dispatch_registry_cache as REGISTRY  # noqa: E402
import dispatch_observation_log as OBS  # noqa: E402
import dispatch_terminal_commit as TERMINAL  # noqa: E402
import dispatch_supervision  # noqa: E402
from split_module_fixture import patch_split, split_patch  # noqa: E402

MISSING_WATCHER_ATTEMPT = unique_attempt_id("att-missing-watcher")
PARENT_ATTEMPT = unique_attempt_id("att-parent")

# D-42 hermeticity: `classify_supervised_shell_command` and the supervisor
# state readers consult the LIVE session's dispatch environment on purpose, so
# running this suite from inside a supervised registered worker used to change
# its verdicts (`AGENT_DISPATCH_COMPLETION_MODE=supervised` alone turns the
# strict owner binding on and makes every unbound dispatch case classify as
# None). Each case supplies its own bindings as explicit arguments; drop the
# ambient ones so the suite measures the code, not its host session.
for _leaked in (
    "AGENT_DISPATCH_COMPLETION_MODE",
    "AGENT_DISPATCH_COMPLETION_STATE_FILE",
    "AGENT_DISPATCH_ATTEMPT_ID",
    "AGENT_DISPATCH_JOBS",
    "AGENT_DISPATCH_SELF_SLUG",
    "AGENT_ROUTE_FILE",
    "AGENT_ROUTE_ID",
    "AGENT_ROUTE_NODE",
):
    os.environ.pop(_leaked, None)


def row(
    status: str,
    attempt: str,
    parent: str,
    slug: str,
    sentinel: str = "",
    *,
    launch_outcome: str = "",
    process_metadata: dict[str, str] | None = None,
) -> str:
    meta = (
        "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        f"attempt_id={attempt},parent_attempt_id={parent},note={sentinel}"
    )
    if launch_outcome or (status == "done" and not process_metadata):
        meta += f",launch_outcome={launch_outcome or 'never-launched'}"
    for key, value in (process_metadata or {}).items():
        meta += f",{key}={value}"
    return f"2026-07-23T00:00:00Z\t{status}\t/repo\t/wt\t{slug}\t{meta}\n"


def session_row(
    status: str,
    attempt: str,
    parent_session: str,
    slug: str,
    *,
    native: bool = True,
    delivery: str | None = None,
    harness: str = "codex",
) -> str:
    meta = (
        "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        "launch_claimed=1,"
        f"attempt_id={attempt},parent_sid={parent_session},harness={harness}"
    )
    selected_delivery = delivery or ("codex-stop-hook" if native else "")
    if selected_delivery:
        meta += f",parent_completion_delivery={selected_delivery}"
    if status == "done":
        meta += ",launch_outcome=never-launched"
    return f"2026-07-23T00:00:00Z\t{status}\t/repo\t/wt\t{slug}\t{meta}\n"


def parallel_row(
    *,
    attempt: str,
    parent: str,
    node: str,
    group: str,
    declared_size: int,
    route_id: str,
    route_file: Path,
) -> str:
    return row(
        "open",
        attempt,
        parent,
        node,
        process_metadata={
            "worktree": str(route_file.parent),
            "route_file": str(route_file),
            "route_id": route_id,
            "route_node": node,
            "parallel_group": group,
            "replica_group": group,
            "reservation_kind": "parallel-batch",
            "batch_declared_size": str(declared_size),
            "batch_group": group,
            "batch_route_id": route_id,
            "batch_parent_attempt_id": parent,
            "batch_attempt_id": attempt,
            "batch_route_node": node,
        },
    )


class DispatchCompletionJoinTest(unittest.TestCase):
    def test_a_wait_is_requested_by_its_own_last_line(self):
        wait = JOIN.RUNTIME_WAIT_SENTINEL
        done = "artifact: /tmp/report.md\nverdict: PASS\nblocker: none"
        for text in (wait, f"  {wait}\n", f"The run is still going.\n\n{wait}", f"a\r\n{wait}\r\n"):
            with self.subTest(requested=text):
                self.assertTrue(JOIN.runtime_wait_requested(text))
        for text in (None, 1, "", "\n", f"I will end with `{wait}`", f"Next: {wait}", f"{wait} soon",
                     f"{wait}\nThen I read the result.", done, f"{done}\n{wait}"):
            with self.subTest(refused=text):
                self.assertFalse(JOIN.runtime_wait_requested(text))

    def test_the_correction_of_an_empty_wait_does_not_ask_to_start_ended_work_again(self):
        for prompt in (JOIN.start_retry_prompt(), JOIN.start_retry_prompt(set())):
            self.assertIn("Runtime wait was rejected", prompt)
            self.assertIn("do not start it again", prompt)
        named = JOIN.start_retry_prompt({"att-b", "att-a"})
        self.assertIn("(registered-only attempts: att-a,att-b)", named)
        self.assertNotIn("do not start it again", named)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs.log"
        self.live = self.root / "live.sh"
        self.live.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.live.chmod(0o755)

    @unittest.skipUnless(sys.platform == "linux", "namespace process evidence is Linux-specific")
    def test_long_lived_join_refreshes_atomic_terminal_child_through_shared_cache(self):
        attempt, parent = "att-cache-join", "att-cache-parent"
        worker = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        identity = D.process_launch_identity(worker.pid)
        namespace = D.process_namespace_identity()
        identity.update(
            harness="codex", worker_type="stage", fallback_hop="same-harness-headless",
            pid_scope="namespace-local", pid_ns=namespace, pid_observer_ns=namespace,
        )
        original = row("open", attempt, parent, "cache-join", process_metadata=identity)
        self.jobs.write_text(original, encoding="utf-8")
        cache = sys.modules["dispatch_registry_cache"]
        signature = lambda info: (info.st_dev, 676767, info.st_size, 17, 19)
        sleeps = [0]

        def publish_terminal_row(_seconds):
            sleeps[0] += 1
            if sleeps[0] != 1:
                return
            worker.terminate()
            worker.wait(timeout=5)
            terminal = dict(
                identity, launch_lifecycle="foreground-scoped",
                launch_outcome="governed-process-reaped",
                group_reap_proof=D.GROUP_REAP_PROOF,
                group_reap_pgid=str(identity["pgid"]),
            )
            replacement = self.jobs.with_name("jobs.terminal")
            replacement.write_text(
                row("done", attempt, parent, "cache-join", "completed-subsession",
                    process_metadata=terminal)
                + row("done", "att-padding", parent, "padding", "x" * 5000),
                encoding="utf-8",
            )
            os.replace(replacement, self.jobs)

        try:
            with (mock.patch.object(cache, "_stat_signature", side_effect=signature),
                  mock.patch.object(JOIN.time, "sleep", side_effect=publish_terminal_row),
                  patch_split(D, "_proc_observation", return_value=("missing", "", "")),
                  patch_split(D, "process_group_observation",
                                    return_value=D.ProcessGroupObservation("empty")),
                  patch_split(D, "attempt_tagged_descendants",
                                    return_value=D.ProcessGroupObservation("empty")),
                  patch_split(D, "attempt_scan_namespace_authority", return_value=True),
                  patch_split(D, "observer_namespace_extinct", return_value="present")):
                receipt = JOIN.join_batch(
                    jobs=self.jobs, parent_attempt_id=parent, interval=0.05, timeout=1,
                    registry_append_only=True,
                )
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)
        self.assertEqual(receipt["state"], "ready", receipt)
        self.assertGreaterEqual(sleeps[0], 1)
        self.assertEqual(receipt["children"][0]["status"], "done")
        self.assertEqual(receipt["children"][0]["reason"], "registry-closed")

    def test_exact_attempt_row_reads_inside_a_passive_registry_scope(self):
        import dispatch_registry_cache
        self.jobs.write_text(row("open", "att-scope", PARENT_ATTEMPT, "scope"), encoding="utf-8")
        original = JOIN.registry_view
        observed = []

        def scoped_view(jobs, *, append_only=False):
            observed.append(dispatch_registry_cache.registry_scope_active())
            return original(jobs, append_only=append_only)

        with mock.patch.object(JOIN, "registry_view", side_effect=scoped_view):
            found = JOIN.exact_attempt_row(self.jobs, "att-scope")
        self.assertEqual(found.attempt_id, "att-scope")
        self.assertEqual(observed, [True])

    def test_cli_still_waits_for_a_live_parent_and_returns_its_receipt(self):
        self.jobs.write_text(row("open", "att-a", PARENT_ATTEMPT, "a"), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(HERE / "dispatch_completion_join.py"),
             "--jobs", str(self.jobs), "--parent-attempt-id", PARENT_ATTEMPT,
             "--interval", "0.02", "--timeout", "0.08"],
            # The bound covers the CLI subprocess's interpreter startup and
            # imports, not the join logic under test (its own --timeout above).
            text=True, capture_output=True, check=False, timeout=30,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "timeout")

    @unittest.skipUnless(sys.platform == "linux", "PR_SET_PDEATHSIG is Linux-specific")
    def test_cli_parent_fence_rechecks_parent_after_setting_signal(self):
        libc = mock.Mock()
        libc.prctl.return_value = 0
        with mock.patch.dict(os.environ, {"HEARTING_JOIN_CONSUMER_PID": "123"}), \
             mock.patch.object(JOIN.os, "getppid", side_effect=(123, 456)), \
             mock.patch.object(JOIN.ctypes, "CDLL", return_value=libc), \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as stopped:
                JOIN._cli_parent_fence()
        self.assertEqual(stopped.exception.code, 70)
        self.assertIn("consumer exited during guard setup", stderr.getvalue())
        self.assertEqual(libc.prctl.call_args.args[:2], (1, signal.SIGTERM))

    def test_cli_rejects_malformed_or_mismatched_expected_consumer_before_registry(self):
        for value in ("", "-1", "1.5", "１２３", "0"):
            with self.subTest(value=value), \
                 mock.patch.dict(os.environ, {"HEARTING_JOIN_CONSUMER_PID": value}), \
                 contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as stopped:
                    JOIN._cli_parent_fence()
                self.assertEqual(stopped.exception.code, 70)
        with mock.patch.dict(os.environ, {"HEARTING_JOIN_CONSUMER_PID": "99999999"}), \
             contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:
                JOIN._cli_parent_fence()
            self.assertEqual(stopped.exception.code, 70)

    @unittest.skipUnless(sys.platform == "linux", "PR_SET_PDEATHSIG is Linux-specific")
    def test_linux_guard_installation_failure_is_fast_and_diagnostic(self):
        libc = mock.Mock()
        libc.prctl.return_value = -1
        with mock.patch.dict(os.environ, {"HEARTING_JOIN_CONSUMER_PID": str(os.getppid())}), \
             mock.patch.object(JOIN.ctypes, "CDLL", return_value=libc), \
             mock.patch.object(JOIN.ctypes, "get_errno", return_value=1), \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as stopped:
                JOIN._cli_parent_fence()
        self.assertEqual(stopped.exception.code, 70)
        self.assertIn("parent-death guard failed", stderr.getvalue())

    def test_non_linux_cli_keeps_timeout_receipt_behavior_and_discloses_limit(self):
        self.jobs.write_text(row("open", "att-a", PARENT_ATTEMPT, "a"), encoding="utf-8")
        runner = (
            "import runpy,sys; sys.platform='darwin'; "
            "sys.argv=[%r,'--jobs',%r,'--parent-attempt-id',%r,"
            "'--interval','0.02','--timeout','0.08']; "
            "runpy.run_path(%r,run_name='__main__')"
        ) % (str(HERE / "dispatch_completion_join.py"), str(self.jobs), PARENT_ATTEMPT,
             str(HERE / "dispatch_completion_join.py"))
        env = os.environ.copy()
        env["HEARTING_JOIN_CONSUMER_PID"] = str(os.getpid())
        result = subprocess.run(
            [sys.executable, "-c", runner], text=True, capture_output=True,
            env=env, check=False, timeout=30,  # subprocess startup/import bound, as above
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "timeout")
        self.assertIn("parent-lifetime guarantee is unproven on darwin", result.stderr)

    def test_all_production_join_callers_refresh_pid_env_and_keep_custom_argv(self):
        callers = (
            ("claude-session-supervisor.py", {
                "join_interval": 0.02, "join_timeout": 1,
            }),
            ("codex-app-server-supervisor.py", {
                "join_interval": 0.02, "join_timeout": 1,
            }),
            ("codex-managed-completion.py", {
                "interval": 0.02, "timeout": 1, "parent_session_id": None,
                "queue_socket": None,
            }),
        )
        class CapturedCall(Exception):
            pass

        old = os.environ.get("HEARTING_JOIN_CONSUMER_PID")
        os.environ["HEARTING_JOIN_CONSUMER_PID"] = "stale-parent"
        os.environ["JOIN_ENV_FIXTURE"] = "preserved"
        try:
            for filename, timing in callers:
                with self.subTest(caller=filename):
                    path = HERE / filename
                    spec = importlib.util.spec_from_file_location(
                        "join_caller_" + filename.replace("-", "_"), path
                    )
                    module = importlib.util.module_from_spec(spec)
                    assert spec.loader is not None
                    spec.loader.exec_module(module)
                    args = SimpleNamespace(
                        join_command="custom-join --keep-this", jobs=str(self.jobs),
                        parent_attempt_id=PARENT_ATTEMPT, **timing,
                    )
                    captured = {}

                    def stop_before_wait(command, **kwargs):
                        captured["command"] = command
                        captured.update(kwargs)
                        raise CapturedCall()

                    with mock.patch.object(module.subprocess, "run", side_effect=stop_before_wait), \
                         mock.patch.object(module, "emit", lambda *_a, **_k: None) if hasattr(module, "emit") else contextlib.nullcontext():
                        with self.assertRaises(CapturedCall):
                            module.run_join(args, {"att-child"})
                    self.assertEqual(captured["command"][:2], ["custom-join", "--keep-this"])
                    self.assertEqual(captured["env"]["HEARTING_JOIN_CONSUMER_PID"], str(os.getpid()))
                    self.assertEqual(captured["env"]["JOIN_ENV_FIXTURE"], "preserved")
                    self.assertIsNot(captured["env"], os.environ)
        finally:
            if old is None:
                os.environ.pop("HEARTING_JOIN_CONSUMER_PID", None)
            else:
                os.environ["HEARTING_JOIN_CONSUMER_PID"] = old
            os.environ.pop("JOIN_ENV_FIXTURE", None)

    @staticmethod
    def _wait_pid_stopped(pid: int, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                stat_line = Path(f"/proc/{pid}/stat").read_text()
            except FileNotFoundError:
                return True
            if stat_line.rsplit(") ", 1)[1][0] == "Z":
                return True
            time.sleep(0.02)
        return False

    @unittest.skipUnless(sys.platform == "linux", "Linux process guard evidence")
    def test_parent_loss_before_interpreter_start_is_rejected_before_registry_access(self):
        original_jobs = row("open", "att-a", PARENT_ATTEMPT, "a").encode()
        self.jobs.write_bytes(original_jobs)
        wrapper = self.root / "late-python"
        wrapper.write_text(
            "#!/bin/sh\nsleep 0.25\nexec " + shlex.quote(sys.executable) + " "
            + shlex.quote(str(HERE / "dispatch_completion_join.py"))
            + " \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        command = [str(wrapper), "--jobs", str(self.jobs), "--parent-attempt-id",
                   PARENT_ATTEMPT, "--interval", "0.02", "--timeout", "60"]
        parent_script = (
            "import os,subprocess,sys\n"
            "env=os.environ.copy(); env['HEARTING_JOIN_CONSUMER_PID']=str(os.getpid())\n"
            "child=subprocess.Popen(%r,env=env,stdin=subprocess.DEVNULL,"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
            "print(child.pid,flush=True)\n"
        ) % command
        result = subprocess.run(
            [sys.executable, "-c", parent_script], capture_output=True, text=True,
            check=False, timeout=30,  # subprocess startup bound, as above
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self._wait_pid_stopped(int(result.stdout.strip())))
        self.assertEqual(self.jobs.read_bytes(), original_jobs)

    @unittest.skipUnless(sys.platform == "linux", "Linux process guard evidence")
    def test_parent_loss_after_guard_install_and_during_project_import_exits_join(self):
        original_jobs = row("open", "att-a", PARENT_ATTEMPT, "a").encode()
        self.jobs.write_bytes(original_jobs)
        cases = ("after-install", "slow-import")
        for case in cases:
            with self.subTest(window=case):
                fixture = self.root / case
                fixture.mkdir()
                marker = fixture / "entered"
                if case == "after-install":
                    sitecustomize = (
                        "import os,sys,time\n"
                        "def trace(frame,event,arg):\n"
                        "  if frame.f_code.co_name=='_cli_parent_fence' and event=='return':\n"
                        "    open(os.environ['JOIN_WINDOW_MARKER'],'w').write('installed')\n"
                        "    time.sleep(30)\n"
                        "  return trace\n"
                        "sys.setprofile(trace)\n"
                    )
                else:
                    sitecustomize = (
                        "import builtins,os,time\n"
                        "original=builtins.__import__\n"
                        "def delayed(name,*args,**kwargs):\n"
                        "  if name=='dispatch_attempt_policy':\n"
                        "    open(os.environ['JOIN_WINDOW_MARKER'],'w').write('importing')\n"
                        "    time.sleep(30)\n"
                        "  return original(name,*args,**kwargs)\n"
                        "builtins.__import__=delayed\n"
                    )
                (fixture / "sitecustomize.py").write_text(sitecustomize, encoding="utf-8")
                join_command = [
                    sys.executable, str(HERE / "dispatch_completion_join.py"),
                    "--jobs", str(self.jobs), "--parent-attempt-id", PARENT_ATTEMPT,
                    "--interval", "0.02", "--timeout", "60",
                ]
                parent_script = (
                    "import os,subprocess,sys,time\n"
                    "env=os.environ.copy(); env['HEARTING_JOIN_CONSUMER_PID']=str(os.getpid())\n"
                    "child=subprocess.Popen(%r,env=env,stdin=subprocess.DEVNULL,"
                    "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                    "print(child.pid,flush=True); time.sleep(30)\n"
                ) % join_command
                env = os.environ.copy()
                env["PYTHONPATH"] = str(fixture)
                env["JOIN_WINDOW_MARKER"] = str(marker)
                parent = subprocess.Popen(
                    [sys.executable, "-c", parent_script], env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                child_pid = int(parent.stdout.readline().strip())
                try:
                    # Bound covers the join subprocess reaching the window
                    # (startup and imports under load), not the window itself.
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline and not marker.exists():
                        time.sleep(0.01)
                    self.assertTrue(marker.exists(), f"join never reached {case} window")
                    parent.kill()
                    parent.wait(timeout=3)
                    self.assertTrue(self._wait_pid_stopped(child_pid),
                                    f"join remained alive after parent loss in {case}")
                    self.assertEqual(self.jobs.read_bytes(), original_jobs)
                finally:
                    if parent.poll() is None:
                        parent.kill()
                        parent.wait(timeout=3)
                    parent.stdout.close()
                    parent.stderr.close()

    @unittest.skipUnless(sys.platform == "linux", "Linux child-subreaper evidence")
    def test_expected_parent_fence_survives_subreaper_reparenting(self):
        self.jobs.write_text(row("open", "att-a", PARENT_ATTEMPT, "a"), encoding="utf-8")
        fixture = self.root / "subreaper"
        fixture.mkdir()
        marker = fixture / "installed"
        (fixture / "sitecustomize.py").write_text(
            "import os,sys,time\n"
            "def trace(frame,event,arg):\n"
            "  if frame.f_code.co_name=='_cli_parent_fence' and event=='return':\n"
            "    open(os.environ['JOIN_WINDOW_MARKER'],'w').write('ready')\n"
            "    time.sleep(30)\n"
            "  return trace\n"
            "sys.setprofile(trace)\n",
            encoding="utf-8",
        )
        join_command = [
            sys.executable, str(HERE / "dispatch_completion_join.py"),
            "--jobs", str(self.jobs), "--parent-attempt-id", PARENT_ATTEMPT,
            "--interval", "0.02", "--timeout", "60",
        ]
        parent_script = (
            "import os,subprocess,sys,time\n"
            "env=os.environ.copy(); env['HEARTING_JOIN_CONSUMER_PID']=str(os.getpid())\n"
            "child=subprocess.Popen(%r,env=env,stdin=subprocess.DEVNULL,"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
            "print(child.pid,flush=True); time.sleep(30)\n"
        ) % join_command
        controller = (
            "import ctypes,os,subprocess,sys,time\n"
            "libc=ctypes.CDLL(None,use_errno=True)\n"
            "if libc.prctl(36,1,0,0,0)!=0: raise SystemExit(77)\n"
            "parent=subprocess.Popen([sys.executable,'-c',%r],stdout=subprocess.PIPE,"
            "stderr=subprocess.PIPE,text=True)\n"
            "pid=int(parent.stdout.readline().strip())\n"
            "deadline=time.monotonic()+30\n"
            "while not os.path.exists(os.environ['JOIN_WINDOW_MARKER']) and time.monotonic()<deadline: time.sleep(.01)\n"
            "if not os.path.exists(os.environ['JOIN_WINDOW_MARKER']): raise SystemExit(78)\n"
            "parent.kill(); parent.wait(timeout=3)\n"
            "deadline=time.monotonic()+30\n"
            "while time.monotonic()<deadline:\n"
            "  try: got,status=os.waitpid(pid,os.WNOHANG)\n"
            "  except ChildProcessError: raise SystemExit(79)\n"
            "  if got: print(os.waitstatus_to_exitcode(status)); raise SystemExit(0)\n"
            "  time.sleep(.02)\n"
            "raise SystemExit(80)\n"
        ) % parent_script
        env = os.environ.copy()
        env["PYTHONPATH"] = str(fixture)
        env["JOIN_WINDOW_MARKER"] = str(marker)
        result = subprocess.run([sys.executable, "-c", controller], env=env,
                                capture_output=True, text=True, timeout=90)
        if result.returncode == 77:
            self.skipTest("PR_SET_CHILD_SUBREAPER is unavailable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(-signal.SIGTERM))
        self.assertEqual(self.jobs.read_bytes(), row("open", "att-a", PARENT_ATTEMPT, "a").encode())

    @unittest.skipUnless(sys.platform == "linux", "PR_SET_PDEATHSIG is Linux-specific")
    def test_cli_exits_when_its_direct_result_consumer_dies(self):
        self.jobs.write_text(row("open", "att-a", PARENT_ATTEMPT, "a"), encoding="utf-8")
        join_command = [
            sys.executable, str(HERE / "dispatch_completion_join.py"),
            "--jobs", str(self.jobs), "--parent-attempt-id", PARENT_ATTEMPT,
            "--interval", "0.02", "--timeout", "60",
        ]
        # The consumer exits only after the join child reports its parent
        # fence installed (the marker below), never after a fixed sleep: a
        # startup-sized sleep races the child's imports under load, leaving
        # the child to start with its consumer already gone.
        fixture = self.root / "consumer-death"
        fixture.mkdir()
        marker = fixture / "installed"
        (fixture / "sitecustomize.py").write_text(
            "import os,sys\n"
            "def trace(frame,event,arg):\n"
            "  if frame.f_code.co_name=='_cli_parent_fence' and event=='return':\n"
            "    open(os.environ['JOIN_WINDOW_MARKER'],'w').write('ready')\n"
            "  return trace\n"
            "sys.setprofile(trace)\n",
            encoding="utf-8",
        )
        parent_script = (
            "import os,subprocess,sys,time\n"
            "child=subprocess.Popen(%r,stdin=subprocess.DEVNULL,"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
            "print(child.pid,flush=True)\n"
            "deadline=time.monotonic()+30\n"
            "while not os.path.exists(os.environ['JOIN_WINDOW_MARKER']) and time.monotonic()<deadline: time.sleep(.01)\n"
        ) % join_command
        env = os.environ.copy()
        env["PYTHONPATH"] = str(fixture)
        env["JOIN_WINDOW_MARKER"] = str(marker)
        parent = subprocess.Popen(
            [sys.executable, "-c", parent_script], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        child_pid = None
        try:
            line = parent.stdout.readline()
            self.assertTrue(line.strip(), "parent did not publish the join pid")
            child_pid = int(line.strip())
            parent_status = parent.wait(timeout=90)
            self.assertTrue(marker.exists(), "join never installed its parent fence")
            self.assertEqual(parent_status, 0, parent.stderr.read())
            parent.stdout.close()
            parent.stderr.close()

            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    stat_line = Path(f"/proc/{child_pid}/stat").read_text()
                    state = stat_line.rsplit(") ", 1)[1][0]
                except FileNotFoundError:
                    break
                if state == "Z":
                    break
                time.sleep(.02)
            else:
                self.fail("join remained live after its direct parent exited")
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=3)
            if child_pid is not None:
                try:
                    stat_line = Path(f"/proc/{child_pid}/stat").read_text()
                    if stat_line.rsplit(") ", 1)[1][0] != "Z":
                        os.kill(child_pid, signal.SIGKILL)
                except (FileNotFoundError, ProcessLookupError):
                    pass

    def test_a_finished_owner_closes_only_the_chain_successors_it_never_started(self):
        # BC rt-96bab699: a correction stopped a serial chain, the owner reported BLOCKED, and the
        # successors registered up front were then demanded to start, twice, until the owner died.
        chain = ",session_chain_id=ssc-fixture,subsession_mode=serial,launch_claimed=0"
        self.jobs.write_text(
            row("open", "att-s2", PARENT_ATTEMPT, "s2", process_metadata={"subsession_index": "2"}).replace("\n", chain + "\n")
            + row("open", "att-s3", PARENT_ATTEMPT, "s3", process_metadata={"subsession_index": "3"}).replace("\n", chain + "\n")
            + row("open", "att-seen", PARENT_ATTEMPT, "seen").replace("\n", chain + "\n")
            + row("open", "att-plain", PARENT_ATTEMPT, "plain").replace("\n", ",launch_claimed=0\n")
            + row("open", "att-running", PARENT_ATTEMPT, "running", process_metadata={
                "launch_claimed": "1", "launch_started": "1"}).replace("\n", chain + "\n").replace(
                    ",launch_claimed=0\n", "\n"),
            encoding="utf-8")
        rows = JOIN.current_children(self.jobs, PARENT_ATTEMPT)
        handoff = "artifact: -\nverdict: BLOCKED\nblocker: the user reduced verification"
        for text in ("runtime_wait: registered-children", "Stopping the chain.", None):
            self.assertEqual(JOIN.cancel_unstarted_chain_successors(self.jobs, set(), rows, text), frozenset())
        self.assertEqual(JOIN.cancel_unstarted_chain_successors(self.jobs, {"att-seen"}, rows, handoff),
                         frozenset({"att-s2", "att-s3"}))
        after = {child.attempt_id: child for child in JOIN.current_children(self.jobs, PARENT_ATTEMPT)}
        for attempt in ("att-s2", "att-s3"):
            self.assertEqual(after[attempt].status, "done")
            self.assertEqual(after[attempt].metadata["launch_outcome"], "never-launched")
            self.assertEqual(after[attempt].metadata["failure_class"], "cancelled")
            self.assertEqual(D.attempt_process_quiescence(after[attempt].metadata).state, "quiescent")
        for attempt in ("att-seen", "att-plain", "att-running"):
            self.assertEqual(after[attempt].status, "open")

    def test_required_action_matches_receipt_and_harvest_contract(self):
        self.assertEqual(
            JOIN.required_action_for_attempt("open", {}), "complete-open"
        )
        self.assertEqual(
            JOIN.required_action_for_attempt("done", {"failure_class": "pass"}),
            "advance-completed",
        )
        self.assertEqual(
            JOIN.required_action_for_attempt("done", {"note": "completed-supervisor"}),
            "advance-completed",
        )
        self.assertEqual(
            JOIN.required_action_for_attempt("done", {"failure_class": "contract"}),
            "inspect-done-failure",
        )

    def receiptless_row(self, harness="codex"):
        return row("open", "att-recovery", "att-parent", "a", process_metadata={
            "harness": harness, "pid": "999999", "pid_start": "42", "pgid": "999999",
            "pid_scope": "namespace-local", "pid_observer_ns": "pid:[999999999]",
        })

    def residue_row(self, attempt="att-residue", with_envelope=False):
        """Open slice row sealed `attempt-tagged-residue-v1` whose residue has since exited."""
        namespace = D.process_namespace_identity()
        metadata = {
            "harness": "claude", "fallback_hop": "same-harness-headless", "worker_type": "stage",
            "pid": "99999996", "pid_start": D.process_start_ticks(os.getpid()), "pgid": "99999996",
            "pid_scope": "namespace-local", "pid_observer_ns": namespace, "pid_ns": namespace,
            "launch_lifecycle": "detached", "launch_outcome": "governed-process-group-drained",
            "group_reap_proof": D.GROUP_REAP_PROOF, "group_reap_pgid": "99999996",
            "attempt_descendant_proof": D.ATTEMPT_DESCENDANT_RESIDUE_PROOF,
            "attempt_descendant_residue": "99999997:2", "attempt_descendant_residue_count": "1",
            "attempt_descendant_residue_basis": "terminal-envelope",
            "attempt_descendant_residue_at": "2026-10-02T04:05:30Z",
            "attempt_descendant_observer_ns": namespace,
        }
        if with_envelope:
            log = self.root / f"{attempt}.jsonl"
            log.write_text('{"type":"result","subtype":"success"}\n', encoding="utf-8")
            metadata["log_file"] = str(log)
        return row("open", attempt, "att-parent", "a", process_metadata=metadata)

    def test_recovery_upgrades_a_drained_residue_row_before_cancellation(self):
        self.jobs.write_text(self.residue_row())
        child = JOIN.current_children(self.jobs, "att-parent")[0]
        with mock.patch.object(JOIN.subprocess, "run") as run:
            outcome = JOIN.recover_receiptless_attempt(self.jobs, child)
        run.assert_not_called()
        self.assertEqual((outcome["changed"], outcome["closed"], outcome["reason"]),
                         (True, False, "residue-drain-refreshed"))
        saved = JOIN.current_attempt_row(self.jobs, "att-residue")
        self.assertEqual(saved.status, "open")
        self.assertEqual(saved.metadata["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)

    def missing_watcher_row(self):
        fields = self.residue_row(attempt=MISSING_WATCHER_ATTEMPT, with_envelope=True).strip().split("\t")
        metadata = D.parse_registry_metadata(fields[5])
        for key in tuple(metadata):
            if key.startswith(("group_reap_", "attempt_descendant_")) or key == "launch_outcome":
                metadata.pop(key)
        metadata.update(reap_watch="post-exit", reap_watch_pid="99999995")
        fields[5] = ",".join(f"{key}={value}" for key, value in metadata.items())
        return "\t".join(fields) + "\n"

    def test_join_settles_when_the_post_exit_watcher_disappeared_without_a_receipt(self):
        # A real harmless process stays alive until its watcher has exited.
        worker = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                  stdin=subprocess.PIPE, start_new_session=True,
                                  env={**os.environ, "AGENT_DISPATCH_ATTEMPT_ID": MISSING_WATCHER_ATTEMPT})
        try:
            start = D.process_start_ticks(worker.pid)
            watcher = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
            watcher.wait(timeout=30)
            self.assertIsNone(worker.poll())
            fields = self.missing_watcher_row().strip().split("\t")
            metadata = D.parse_registry_metadata(fields[5])
            metadata.update(pid=str(worker.pid), pid_start=start, pgid=str(worker.pid),
                            reap_watch_pid=str(watcher.pid))
            fields[5] = ",".join(f"{key}={value}" for key, value in metadata.items())
            self.jobs.write_text("\t".join(fields) + "\n")
            worker.communicate(input=b"", timeout=30)
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=3)
            if worker.stdin and not worker.stdin.closed:
                worker.stdin.close()
        child = JOIN.current_attempt_row(self.jobs, MISSING_WATCHER_ATTEMPT)
        stalled = D.attempt_process_quiescence(child.metadata, terminal_receipt=True)
        self.assertEqual(stalled.reason, "post-exit-receipt-incomplete")
        with mock.patch.object(JOIN.subprocess, "run") as run:
            recovery = JOIN.recover_receiptless_attempt(self.jobs, child)
        self.assertTrue(recovery.get("changed"), recovery)
        run.assert_not_called()  # no replacement, cancellation or manual watcher command
        fresh = JOIN.current_attempt_row(self.jobs, child.attempt_id)
        self.assertEqual(fresh.metadata["launch_outcome"], "governed-process-group-drained")
        self.assertEqual(D.attempt_process_quiescence(fresh.metadata, terminal_receipt=True).state, "quiescent")

        def settle(_jobs, current, _previous=None):
            self.assertEqual(current.attempt_id, child.attempt_id)
            self.assertEqual(current.metadata["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
            self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t")
                                 .replace("note=,", "note=completed-subsession,"))
            return {"attempt_id": current.attempt_id, "closed": True, "reason": "completed-subsession"}

        with mock.patch.object(JOIN, "settle_finished_attempt", side_effect=settle):
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent", timeout=2,
                                      interval=0.01, recover_receiptless=True)
        self.assertEqual(receipt["state"], "ready", receipt)

    def test_missing_watcher_drain_keeps_live_unknown_and_foreign_process_guards(self):
        self.jobs.write_text(self.missing_watcher_row())
        original = self.jobs.read_bytes()
        cases = [
            ("foreign-or-unknown-host", "attempt_process_quiescence",
             D.ProcessQuiescence("unverifiable", "process-boot-unverifiable")),
            ("watcher-live", "process_observation", ("present", "42", "S")),
            ("watcher-unreadable", "process_observation", ("inaccessible", "", "")),
            ("foreign-namespace", "attempt_scan_namespace_authority", False),
            ("group-live", "process_group_observation", D.ProcessGroupObservation("populated", ((4242, "42", "S"),))),
            ("group-unreadable", "process_group_observation", D.ProcessGroupObservation("unverifiable", ())),
            ("descendant-live", "attempt_tagged_descendants", D.ProcessGroupObservation("populated", ((4242, "42", "S"),))),
        ]
        for name, helper, result in cases:
            self.jobs.write_bytes(original)
            with self.subTest(case=name), patch_split(D, helper, return_value=result):
                recovery = D.resolve_residue_drain(self.jobs, MISSING_WATCHER_ATTEMPT, apply=True)
                self.assertFalse(recovery.get("changed"), recovery)
                self.assertEqual(self.jobs.read_bytes(), original)

    def test_readiness_leaves_a_namespace_local_lost_watcher_to_the_recovering_join(self):
        # Its drain must be repeated from the recording namespace first; a read-only
        # wait neither repeats it nor commits anything (the recovering join above does).
        self.jobs.write_text(self.missing_watcher_row())
        before = self.jobs.read_bytes()
        with mock.patch.object(JOIN, "run_route_completion") as complete, \
                mock.patch.object(JOIN, "resolve_residue_drain") as drain:
            receipt = JOIN.join_selected_attempts(
                jobs=self.jobs, expected_attempts={MISSING_WATCHER_ATTEMPT}, recover=False)
        complete.assert_not_called()
        drain.assert_not_called()
        self.assertNotEqual(receipt["state"], "ready", receipt)
        self.assertEqual(self.jobs.read_bytes(), before)

    def test_join_proceeds_after_residue_drain_refresh(self):
        self.jobs.write_text(self.residue_row(with_envelope=True))
        before = JOIN.current_attempt_row(self.jobs, "att-residue")
        stalled = D.attempt_process_quiescence(before.metadata, terminal_receipt=True)
        self.assertEqual((stalled.state, stalled.reason), ("unverifiable", "post-exit-receipt-incomplete"))

        def settle(child):
            self.assertEqual(child.attempt_id, "att-residue")
            self.assertEqual(child.metadata["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
            self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t")
                                 .replace("note=,", "note=completed-subsession,"))
            return {"attempt_id": child.attempt_id, "closed": True, "reason": "completed-subsession"}

        with mock.patch.object(JOIN, "settle_finished_attempt", side_effect=lambda jobs, child, *_: settle(child)):
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent", timeout=5,
                                      interval=0.05, recover_receiptless=True)
        self.assertEqual(receipt["state"], "ready", receipt)
        self.assertEqual(receipt["children"][0]["status"], "done")

    def test_live_residue_pids_are_published_in_the_join_observation(self):
        self.jobs.write_text(self.residue_row())
        populated = D.ProcessGroupObservation("populated", ((4242, "900", "S"),))
        with patch_split(D, "attempt_tagged_descendants", return_value=populated), \
             mock.patch.object(JOIN, "residue_live_pids", return_value=(4242,)):
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent", timeout=0,
                                      recover_receiptless=True)
        self.assertEqual(receipt["state"], "timeout")
        identity = {"parent_attempt_id": "att-parent"}
        record = JOIN.read_join_observation(self.jobs, identity, now=time.time())
        self.assertEqual(record["children"][0]["reason"], "process-alive")
        self.assertEqual(record["children"][0]["residue_pids"], [4242])

    def test_sealed_portable_cleanup_joins_without_repeated_registry_writes(self):
        namespace = D.process_namespace_identity()
        metadata = {
            "harness": "codex", "fallback_hop": "same-harness-headless", "worker_type": "stage",
            "pid": "99999996", "pgid": "99999996",
            "pid_start": D.process_start_ticks(os.getpid()), "pid_ns": namespace,
            "pid_observer_ns": namespace, "launch_lifecycle": "detached",
            "launch_outcome": "governed-process-group-drained",
            "group_reap_proof": D.GROUP_REAP_PROOF, "group_reap_pgid": "99999996",
            "attempt_descendant_proof": D.ATTEMPT_DESCENDANT_PROOF,
            "attempt_descendant_observer_ns": namespace,
            "delivery_receipt_b64": "original-delivery",
        }
        self.jobs.write_text(row("done", "att-portable-ready", "att-parent", "a",
                                 "completed-subsession", process_metadata=metadata))
        denied = D.ProcessGroupObservation(
            "unverifiable", reason="procfs-environ:997325:same-uid-unobservable")
        with patch_split(D, "process_group_observation", return_value=D.ProcessGroupObservation("empty")), \
             patch_split(D, "attempt_tagged_descendants", return_value=denied):
            sealed = D.resolve_attempt_cleanup(self.jobs, "att-portable-ready", apply=True)
            self.assertTrue(sealed["changed"], sealed)
            original = self.jobs.read_bytes()
            for _ in range(2):
                recovery = JOIN.recover_receiptless_attempt(
                    self.jobs, JOIN.current_attempt_row(self.jobs, "att-portable-ready"))
                self.assertTrue(recovery["settled"], recovery)
                self.assertFalse(recovery["changed"], recovery)
                receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                                          timeout=0, recover_receiptless=True)
                self.assertEqual(receipt["state"], "ready", receipt)
                self.assertEqual(receipt["children"][0]["status"], "done")
                self.assertEqual(self.jobs.read_bytes(), original)
        self.assertNotIn("retry_attempt_id", JOIN.current_attempt_row(
            self.jobs, "att-portable-ready").metadata)

    def test_join_settles_exact_dead_stage_and_cleanup_in_shared_dirty_worktree(self):
        shared=self.root / "shared"; shared.mkdir()
        def git(*args):
            subprocess.run(["git","-C",str(shared),*args],check=True,capture_output=True)
        git("init","-q"); git("config","user.email","test@example.test"); git("config","user.name","Test")
        (shared / "dirty").write_text("committed"); git("add","."); git("commit","-qm","initial")
        (shared / "dirty").write_text("uncommitted")
        owner=subprocess.Popen(["sleep","60"],cwd=shared)
        worker=subprocess.Popen([sys.executable,"-c","import sys; sys.stdin.read()"],
                                stdin=subprocess.PIPE,start_new_session=True)
        identity=D.process_launch_identity(worker.pid)
        identity.update(fallback_hop="same-harness-headless", worker_type="stage", pid_scope="namespace-local")
        worker.stdin.close(); worker.wait(timeout=5)
        self.jobs.write_text(row("open","att-silent-stage","att-parent","silent",
                                 process_metadata=identity).replace("\t/wt\t",f"\t{shared}\t"))
        try:
            receipt=JOIN.join_batch(jobs=self.jobs,parent_attempt_id="att-parent",
                                    timeout=5,interval=0.01,recover_receiptless=True)
            self.assertEqual(receipt["state"],"ready",receipt)
            saved=JOIN.current_attempt_row(self.jobs,"att-silent-stage")
            self.assertEqual(saved.status,"done")
            self.assertIn(saved.metadata["note"],{"dead-exact-pid","dead-namespace-absent"})
            self.assertIn("cleanup_receipt_digest",saved.metadata)
            self.assertIsNone(owner.poll())
            self.assertEqual((shared/"dirty").read_text(),"uncommitted")
        finally:
            owner.terminate(); owner.wait(timeout=5)

    def extinct_foreign_namespace_metadata(self):
        if not D._current_observer_is_host_like():
            self.skipTest("requires a host procfs observer")
        metadata={"pid":"99999999","pgid":"99999999","pid_start":D.process_start_ticks(os.getpid()),
                  "pid_scope":"namespace-local","pid_observer_ns":"pid:[999999999]",
                  "pid_ns":"pid:[999999999]",
                  "fallback_hop":"same-harness-headless","worker_type":"stage"}
        proof=D.prove_attempt_quiescence(
            {**metadata,"attempt_id":"att-extinct-stage","registered_worker":"1"},
            max_wait_seconds=0,allow_namespace_extinct=True)
        if not proof.proven:
            self.skipTest("host procfs cannot prove foreign namespace extinction: " + proof.reason)
        return metadata

    def test_host_join_closes_extinct_foreign_namespace_as_exact_death_without_retry(self):
        # A namespace that left the host is an exact death (5th Codex run):
        # the join's exact-dead reconcile closes it directly, with the cleanup
        # proof sealed, instead of the receipt-unavailable cancellation. The
        # join itself still launches nothing.
        metadata = self.extinct_foreign_namespace_metadata()
        self.jobs.write_text(row("open","att-extinct-stage","att-parent","foreign",process_metadata=metadata))
        receipt=JOIN.join_batch(jobs=self.jobs,parent_attempt_id="att-parent",
                                timeout=10,interval=0.01,recover_receiptless=True)
        self.assertEqual(receipt["state"],"ready",receipt)
        saved=JOIN.current_attempt_row(self.jobs,"att-extinct-stage")
        self.assertEqual(saved.metadata["note"],"dead-namespace-absent")
        self.assertIn("cleanup_receipt_digest",saved.metadata)
        self.assertNotIn("cancellation_quiescence_receipt",saved.metadata)
        self.assertEqual(len(self.jobs.read_text().splitlines()),1)

    def test_closed_foreign_namespace_settles_across_operational_surfaces(self):
        metadata = {**self.extinct_foreign_namespace_metadata(), "failure_class": "contract"}
        for surface in ("join", "reconcile", "attempt-ready"):
            with self.subTest(surface=surface):
                jobs = self.root / f"{surface}.jobs.log"
                attempt = f"att-closed-{surface}"
                jobs.write_text(row("done", attempt, "att-parent", "closed",
                                    sentinel="dead-worker-silent-exit", process_metadata=metadata))
                if surface == "join":
                    receipt = JOIN.join_batch(jobs=jobs, parent_attempt_id="att-parent",
                                              timeout=5, interval=0.01, recover_receiptless=True)
                    self.assertEqual(receipt["state"], "ready", receipt)
                else:
                    command = ([sys.executable, str(HERE / "dispatch-registry.py"),
                                "reconcile", "--attempt", attempt, "--apply"]
                               if surface == "reconcile" else
                               [sys.executable, str(HERE / "dispatch-attempt-ready.py"),
                                "--attempt-id", attempt, "--settle"])
                    if surface == "reconcile":
                        original = jobs.read_bytes()
                        preview = subprocess.run([arg for arg in command if arg != "--apply"]
                                                 + ["--jobs", str(jobs)],
                                                 capture_output=True, text=True, timeout=15)
                        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
                        self.assertEqual(jobs.read_bytes(), original)
                    result = subprocess.run(command + ["--jobs", str(jobs)],
                                            capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 0 if surface == "reconcile" else 3,
                                     result.stdout + result.stderr)
                saved = JOIN.current_attempt_row(jobs, attempt)
                self.assertEqual(saved.status, "done")
                self.assertEqual(saved.metadata["note"], "dead-worker-silent-exit")
                self.assertEqual(saved.metadata["failure_class"], "contract")
                # A host observer now reads the extinct namespace itself as
                # quiescent, so join and attempt-ready are settled without a
                # recovery round; reconcile still seals the cleanup proof.
                self.assertEqual(
                    D.attempt_process_quiescence(saved.metadata, terminal_receipt=True).state,
                    "quiescent")
                if surface == "reconcile":
                    self.assertIn("cleanup_receipt_digest", saved.metadata)
                    sealed = jobs.read_bytes()
                    repeated = subprocess.run(command + ["--jobs", str(jobs)],
                                              capture_output=True, text=True, timeout=15)
                    self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
                    self.assertEqual(jobs.read_bytes(), sealed)
                self.assertNotIn("cancellation_quiescence_receipt", saved.metadata)
                result = subprocess.run(
                    [sys.executable, str(HERE / "dispatch-attempt-ready.py"),
                     "--attempt-id", attempt, "--jobs", str(jobs)],
                    capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)["state"], "terminal")

    def test_exact_death_reply_requires_same_attempt_and_lock_revalidation(self):
        self.jobs.write_text(self.receiptless_row())
        child=JOIN.current_children(self.jobs,"att-parent")[0]
        for aid, category, revalidated in (("foreign","exact-dead",True),(child.attempt_id,"merged",True),(child.attempt_id,"exact-dead",False)):
            payload={"classifier_source":"tools.fleet.model.classify_attempt_evidence",
                     "decisions":[{"attempt_id":aid,"category":category,"revalidated":revalidated,"closed":1}]}
            with mock.patch.object(JOIN.subprocess,"run",return_value=mock.Mock(returncode=0,stdout=json.dumps(payload))):
                self.assertFalse(JOIN.reconcile_exact_dead_attempt(self.jobs,child)["closed"])

    def test_receiptless_recovery_runs_before_timeout_and_rechecks_closure(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.jobs.write_text(self.receiptless_row(harness))
                def settle(jobs, child):
                    self.assertEqual(child.attempt_id, "att-recovery")
                    jobs.write_text(row("done", child.attempt_id, "att-parent", "a",
                                        "cancelled-receipt-unavailable"))
                    return {"attempt_id": child.attempt_id, "closed": True, "reason": "proved"}
                with mock.patch.object(JOIN, "recover_receiptless_attempt", side_effect=settle) as recover:
                    receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                                              timeout=0.2, interval=0.01, recover_receiptless=True)
                recover.assert_called_once()
                self.assertEqual(receipt["state"], "ready")
                self.assertEqual(receipt["children"][0]["status"], "done")

    def test_runtime_session_join_commits_terminal_before_delivering_ready(self):
        # Real process exit can precede the reaper's row commit. The join must
        # own the same writer instead of asking the parent model to harvest.
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness):
                self.jobs.write_text(session_row("open", "att-commit", "parent", "a", harness=harness).rstrip()
                                     + ",launch_outcome=never-launched\n")
                def commit(child, *, jobs):
                    self.assertEqual(child.status, "open")
                    jobs.write_text(session_row("done", child.attempt_id, "parent", "a", harness=harness))
                    return ""
                with mock.patch.object(JOIN, "close_finished_child", side_effect=commit) as close:
                    receipt = JOIN.join_session_batch(jobs=self.jobs, parent_session_id="parent",
                        timeout=0.2, interval=0.01, recover_receiptless=True)
                close.assert_called_once()
                self.assertEqual(receipt["state"], "ready")
                self.assertEqual(receipt["children"][0]["status"], "done")

    def test_failed_or_unconfirmed_terminal_commit_stays_a_runtime_obligation(self):
        for reason in ("completion-rejected", ""):
            with self.subTest(reason=reason):
                self.jobs.write_text(row("open", "att-commit", "att-parent", "a", launch_outcome="never-launched"))
                before = self.jobs.read_bytes()
                with mock.patch.object(JOIN, "close_finished_child", return_value=reason) as close:
                    receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                        timeout=0.1, interval=0.01, recover_receiptless=True)
                close.assert_called_once()
                self.assertEqual(receipt["state"], "timeout")
                self.assertEqual(receipt["children"][0]["reason"], "terminal-commit-pending")
                self.assertEqual(receipt["recovery_diagnostics"][0]["reason"], reason or "terminal-commit-unconfirmed")
                self.assertEqual(self.jobs.read_bytes(), before)

    def test_read_only_ready_join_does_not_commit_and_committed_rows_are_not_reclassified(self):
        self.jobs.write_text(row("open", "att-commit", "att-parent", "a", launch_outcome="never-launched"))
        with mock.patch.object(JOIN, "close_finished_child") as close:
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent", timeout=0)
            self.assertEqual(receipt["state"], "ready")
            close.assert_not_called()
            self.jobs.write_text(row("done", "att-commit", "att-parent", "a", "completed-marker"))
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent", timeout=0,
                                      recover_receiptless=True)
            self.assertEqual(receipt["state"], "ready")
            close.assert_not_called()

    def test_terminal_cleanup_uses_common_proof_and_never_recloses_success(self):
        child=subprocess.Popen([sys.executable,"-c","import sys;sys.stdin.read()"],
                               stdin=subprocess.PIPE,start_new_session=True)
        identity=D.process_launch_identity(child.pid)
        child.stdin.close();child.wait(timeout=5)
        self.jobs.write_text(row("done","att-cleanup","att-parent","a","completed-marker",
            process_metadata={**identity,"pid_scope":"namespace-local",
                "launch_lifecycle":"foreground-scoped","fallback_hop":"same-harness-headless"}))
        original=D.parse_registry_metadata(self.jobs.read_text().strip().split("\t",5)[5])
        receipt=JOIN.join_batch(jobs=self.jobs,parent_attempt_id="att-parent",timeout=0.2,
                               interval=0.01,recover_receiptless=True)
        self.assertEqual(receipt["state"],"ready",receipt)
        fields=self.jobs.read_text().strip().split("\t",5)
        settled=D.parse_registry_metadata(fields[5])
        self.assertEqual(fields[1],"done")
        self.assertEqual({key:settled[key] for key in original},original)
        self.assertIn("cleanup_receipt_digest",settled)
        self.assertNotIn("cancellation_quiescence_receipt",settled)
        exact=JOIN.current_attempt_row(self.jobs,"att-cleanup")
        with mock.patch.object(JOIN,"inspect_terminal_attempt") as classify:
            self.assertEqual(JOIN.close_finished_child(exact,jobs=self.jobs),"")
        classify.assert_not_called()

    def test_unknown_recovery_is_throttled_and_never_grants_completion(self):
        self.jobs.write_text(self.receiptless_row())
        before = self.jobs.read_bytes()
        with mock.patch.object(JOIN, "recover_receiptless_attempt", return_value={
                "attempt_id": "att-recovery", "closed": False, "reason": "namespace-not-extinct"}) as recover:
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                                      timeout=0.15, interval=0.01, recover_receiptless=True)
        recover.assert_called_once()
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(receipt["recovery_diagnostics"][0]["reason"], "namespace-not-extinct")
        self.assertEqual(self.jobs.read_bytes(), before)

    def test_recovery_claim_without_row_change_does_not_release_join(self):
        self.jobs.write_text(self.receiptless_row())
        with mock.patch.object(JOIN, "recover_receiptless_attempt", return_value={
                "attempt_id": "att-recovery", "closed": True, "reason": "claimed"}):
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                                      timeout=0.1, interval=0.01, recover_receiptless=True)
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(receipt["children"][0]["status"], "open")

    def test_read_only_join_does_not_run_recovery(self):
        self.jobs.write_text(self.receiptless_row())
        with mock.patch.object(JOIN, "recover_receiptless_attempt") as recover:
            JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent", timeout=0)
        recover.assert_not_called()
        self.assertFalse((self.root / "join-observations").exists())

    def test_recovery_tool_cannot_claim_a_different_attempt_or_missing_proof(self):
        self.jobs.write_text(self.receiptless_row())
        child = JOIN.current_children(self.jobs, "att-parent")[0]
        for attempt, digest in (("att-foreign", "sha256:abc"), (child.attempt_id, None)):
            with self.subTest(attempt=attempt, digest=digest):
                payload = {"classifier_source": D.AUTOMATIC_RECEIPTLESS_CLASSIFIER,
                           "decisions": [{"attempt_id": attempt, "closed": 1, "receipt_digest": digest}]}
                with mock.patch.object(JOIN.subprocess, "run", return_value=mock.Mock(
                        returncode=0, stdout=json.dumps(payload))) as run:
                    result = JOIN.recover_receiptless_attempt(self.jobs, child)
                self.assertFalse(result["closed"])
                argv = run.call_args.args[0]
                self.assertEqual(argv[argv.index("--attempt") + 1], child.attempt_id)
                self.assertNotIn("--all", argv)

    def test_attention_is_fresh_scoped_diagnostic_not_a_completion_record(self):
        identity = {"parent_attempt_id": "att-parent"}
        child = {"attempt_id": "att-child", "readiness": "pending", "reason": "process-unverifiable"}
        with mock.patch.object(JOIN.time, "time", return_value=1000):
            JOIN.write_join_observation(self.jobs, identity, [child], elapsed=31,
                                        recovery_results={}, eligible_attempt_ids={"att-child"})
        record = JOIN.read_join_observation(self.jobs, identity, now=1001)
        self.assertEqual(record["state"], "attention")
        self.assertFalse(self.jobs.exists())
        self.assertEqual(JOIN.read_join_observation(self.jobs, identity, now=1121), {})
        self.assertEqual(JOIN.read_join_observation(self.jobs, {"parent_attempt_id": "att-other"}, now=1001), {})
        child["readiness"] = "ready"
        with mock.patch.object(JOIN.time, "time", return_value=1002):
            JOIN.write_join_observation(self.jobs, identity, [child], elapsed=33,
                                        recovery_results={}, eligible_attempt_ids=set())
        self.assertEqual(JOIN.read_join_observation(self.jobs, identity, now=1003)["state"], "ready")


    def test_display_write_failure_does_not_terminate_supervision(self):
        self.jobs.write_text(self.receiptless_row())
        with mock.patch.object(JOIN, "recover_receiptless_attempt", return_value={"closed": False}), \
             mock.patch.object(JOIN, "write_join_observation", side_effect=OSError("read-only")):
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent", timeout=0,
                                      recover_receiptless=True)
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(receipt["observation_error"], "join-observation-write-failed")

    def marker_delivery_fixture(self, attempt: str = "att-delivery") -> str:
        evidence = self.root / "execute.md"
        evidence.write_text("fixture evidence\n", encoding="utf-8")
        route = self.root / "route.json"
        route_value = {
            "route_id": "rt-delivery",
            "route_hash": "sha256:" + "5" * 64,
            "registry_digest": "sha256:" + "6" * 64,
            "nodes": [{
                "id": "execute",
                "completion_gate": "code-execute",
                "dispatch_depth": 2,
            }],
        }
        route.write_text(json.dumps(route_value), encoding="utf-8")
        marker = self.root / "execute.json"
        marker_value = {
            "schema_version": 2,
            "sequence": 1,
            "route_id": route_value["route_id"],
            "route_hash": route_value["route_hash"],
            "registry_digest": route_value["registry_digest"],
            "node_id": "execute",
            "completion_gate": "code-execute",
            "attempt_id": attempt,
            "dispatch_depth": 2,
            "transport": "headless",
            "execution_surface": "registered-headless",
            "registered_worker": True,
            "fallback_hop": "same-harness-headless",
            "evidence": {
                "path": str(evidence),
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
            },
        }
        marker.write_text(json.dumps(marker_value), encoding="utf-8")
        (self.root / "execute.1.json").write_text(
            json.dumps(marker_value), encoding="utf-8"
        )
        (self.root / f"execute.{attempt}.attempt.json").write_text(
            json.dumps({
                "schema_version": 2,
                "route_id": route_value["route_id"],
                "node_id": "execute",
                "attempt_id": attempt,
                "dispatch_depth": 2,
                "transport": "headless",
                "execution_surface": "registered-headless",
                "registered_worker": True,
                "fallback_hop": "same-harness-headless",
                "evidence_sha256": marker_value["evidence"]["sha256"],
                "completion_marker": str(marker),
                "completion_marker_history": str(self.root / "execute.1.json"),
            }),
            encoding="utf-8",
        )
        metadata = (
            "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            f"fallback_hop=same-harness-headless,attempt_id={attempt},"
            "route_id=rt-delivery,route_hash=sha256:" + "5" * 64 + ","
            f"route_node=execute,route_file={route},completion_marker={marker},"
            "launch_outcome=never-launched"
        )
        raw = f"2026-08-25T00:00:00Z\topen\t/r\t/w\texecute\t{metadata}"
        self.jobs.write_text(raw + "\n", encoding="utf-8")
        return raw

    def test_current_delivery_state_advances_marker_open_row_once(self):
        self.marker_delivery_fixture()
        with patch_split(
            JOIN,
            "attempt_process_quiescence",
            return_value=JOIN.ProcessQuiescence("quiescent", "fixture"),
        ) as process:
            state = JOIN.current_delivery_state(
                self.jobs, "att-delivery", parent_attempt_id="att-delivery"
            )
        self.assertEqual(process.call_count, 1)
        self.assertTrue(state.advanced)
        self.assertEqual((state.status, state.verdict), ("done", "PASS"))
        self.assertEqual(JOIN.delivery_classification(state), "success")
        self.assertEqual(state.owned_children, 0)

    def test_readonly_delivery_snapshots_match_direct_reads_across_generations(self):
        ready_spec = importlib.util.spec_from_file_location("delivery_ready_fixture", HERE / "dispatch-attempt-ready.py")
        ready = importlib.util.module_from_spec(ready_spec)
        ready_spec.loader.exec_module(ready)
        raw = self.marker_delivery_fixture().replace("\topen\t", "\tdone\t")
        child = ("2026-08-25T00:00:01Z\topen\t/r\t/w\tchild\t"
                 "attempt_id=att-child,parent_attempt_id=att-delivery,registered_worker=1")
        other = "2026-08-25T00:00:02Z\tdone\t/r\t/w\tother\tattempt_id=att-other"
        meta = D.parse_registry_metadata(raw.split("\t")[5])
        kwargs = dict(parent_attempt_id="att-delivery",
                      expected_row_revision=hashlib.sha256(raw.encode()).hexdigest(),
                      expected_process_identity=D.marker_bound_process_identity(meta),
                      process_observation=D.ProcessQuiescence("quiescent", "fixture"), advance=False)

        def observe(payload, *, direct, race=None, evict=False, transition=None):
            self.jobs.write_bytes(base if transition else payload)
            REGISTRY.clear_cache()
            if transition:
                REGISTRY.registry_snapshot(self.jobs)
                if transition == "append":
                    with self.jobs.open("ab") as out:
                        out.write(payload[len(base):])
                else:
                    replacement = self.root / "replacement.log"
                    replacement.write_bytes(payload)
                    os.replace(replacement, self.jobs)
            if evict:
                REGISTRY.registry_snapshot(self.jobs)
                REGISTRY.clear_cache()
            def before_lock(_jobs):
                if race is not None:
                    self.jobs.write_bytes(race)
            with mock.patch.object(DELIVERY, "registry_scope_active", return_value=direct), \
                 mock.patch.object(DELIVERY, "ensure_global_registry_writable", side_effect=before_lock):
                try:
                    result = DELIVERY.marker_bound_delivery_transaction(self.jobs, "att-delivery", **kwargs)
                except D.DispatchContractError as exc:
                    return ("error", exc.reason)
                rows = ready.selected_rows(self.jobs, attempt_id="att-delivery")
                # Keep the join deterministic while exercising its real ready delivery path.
                joined = {"children": [{"attempt_id": "att-delivery", "readiness": "ready"}],
                          "recovery_diagnostics": []}
                with mock.patch.object(JOIN, "join_selected_attempts", return_value=joined), \
                     mock.patch.object(JOIN, "attempt_process_quiescence",
                                       return_value=D.ProcessQuiescence("quiescent", "fixture")):
                    classification = ready.classify_selection(self.jobs, rows)
                with mock.patch.object(JOIN, "attempt_process_quiescence",
                                       return_value=D.ProcessQuiescence("quiescent", "fixture")):
                    full_classification = ready.classify_selection(self.jobs, rows)
                return json.dumps({"rows": rows, "classification": classification,
                                   "full_classification": full_classification,
                                   "delivery": vars(result)}, sort_keys=True, ensure_ascii=False)

        base = (raw + "\n").encode()
        changed = raw.replace("never-launched", "never-launchEd")
        scenarios = {
            "stable": (base, None, False, None),
            "append": (base + (other + "\n").encode(), None, False, "append"),
            "same-size-replacement": ((changed + "\n").encode(), None, False, "replace"),
            "prelock-change-and-child": (base, (changed + "\n" + child + "\n").encode(), False, None),
            "partial-tail": (base + b"unfinished", None, False, None),
            "nonstandard-separator": ((raw + "\u2028" + other + "\n").encode(), None, False, None),
            "evicted-fd": (base, None, True, None),
            "duplicate-id": (base + (raw + "\n").encode(), None, False, None),
        }
        for name, (payload, race, evict, transition) in scenarios.items():
            with self.subTest(name=name):
                before = observe(payload, direct=True, race=race, evict=evict, transition=transition)
                after = observe(payload, direct=False, race=race, evict=evict, transition=transition)
                self.assertEqual(after, before)
                if name == "duplicate-id":
                    self.assertEqual(after, ("error", "attempt-row-not-unique"))
                elif name == "prelock-change-and-child":
                    decision = json.loads(after)["delivery"]
                    self.assertEqual(decision["owned_children"], 1)
                    self.assertFalse(decision["quiescent"])

    def test_readonly_delivery_uses_cache_and_keeps_outer_scope_fresh(self):
        raw = self.marker_delivery_fixture().replace("\topen\t", "\tdone\t")
        self.jobs.write_text(raw + "\n")
        metadata = D.parse_registry_metadata(raw.split("\t")[5])
        kwargs = dict(parent_attempt_id="att-delivery",
                      expected_row_revision=hashlib.sha256(raw.encode()).hexdigest(),
                      expected_process_identity=D.marker_bound_process_identity(metadata),
                      process_observation=D.ProcessQuiescence("quiescent", "fixture"), advance=False)
        original_read = Path.read_text
        direct = []
        def count_read(path, *args, **options):
            if path == self.jobs:
                direct.append(path)
            return original_read(path, *args, **options)
        REGISTRY.clear_cache()
        with mock.patch.object(REGISTRY, "_settled_read", return_value=True):
            REGISTRY.registry_snapshot(self.jobs)
            REGISTRY.reset_metrics()
            with mock.patch.object(DELIVERY, "registry_scope_active", return_value=True), \
                 mock.patch.object(Path, "read_text", count_read):
                original = DELIVERY.marker_bound_delivery_transaction(self.jobs, "att-delivery", **kwargs)
            self.assertEqual(len(direct), 3)
            direct.clear()
            with mock.patch.object(Path, "read_text", count_read):
                one = DELIVERY.marker_bound_delivery_transaction(self.jobs, "att-delivery", **kwargs)
                two = DELIVERY.marker_bound_delivery_transaction(self.jobs, "att-delivery", **kwargs)
            self.assertEqual(original, one)
            self.assertEqual(one, two)
            self.assertEqual(direct, [])
            metrics = REGISTRY.metrics_snapshot()
            self.assertEqual(metrics["bytes_read"], 0)
            self.assertEqual(metrics["delta_bytes_read"], 0)
            self.assertGreaterEqual(metrics["cache_hits"], 6)
            with REGISTRY.registry_read_scope():
                REGISTRY.registry_snapshot(self.jobs)  # pin the old row
                changed = raw.replace("never-launched", "never-launchEd")
                self.jobs.write_text(changed + "\n")
                with mock.patch.object(Path, "read_text", count_read):
                    current = DELIVERY.marker_bound_delivery_transaction(self.jobs, "att-delivery", **kwargs)
                self.assertEqual(current.row_revision, hashlib.sha256(changed.encode()).hexdigest())
                self.assertFalse(current.quiescent)
                self.assertEqual(len(direct), 3)

    def test_current_delivery_state_revision_race_is_attention_without_retry(self):
        self.marker_delivery_fixture("att-delivery-race")
        transaction = JOIN.marker_bound_delivery_transaction

        def race(*args, **kwargs):
            current = self.jobs.read_text(encoding="utf-8")
            self.jobs.write_text(
                current.replace(
                    "launch_outcome=never-launched",
                    "launch_outcome=never-launched,heartbeat=raced",
                ),
                encoding="utf-8",
            )
            return transaction(*args, **kwargs)

        with patch_split(
            JOIN,
            "attempt_process_quiescence",
            return_value=JOIN.ProcessQuiescence("quiescent", "stale"),
        ), mock.patch.object(
            JOIN, "marker_bound_delivery_transaction", side_effect=race
        ) as called:
            state = JOIN.current_delivery_state(
                self.jobs,
                "att-delivery-race",
                parent_attempt_id="att-delivery-race",
            )
        self.assertEqual(called.call_count, 1)
        self.assertFalse(state.advanced)
        self.assertFalse(state.quiescent)
        self.assertEqual(state.status, "open")
        self.assertEqual(JOIN.delivery_classification(state), "attention")

    def test_delivery_timing_projection_is_complete_and_versioned(self):
        projected = JOIN.delivery_timing_fields(join_completed_ns=17)
        self.assertEqual(projected["delivery_timing_schema_version"], 1)
        self.assertEqual(projected["join_completed_ns"], 17)
        self.assertEqual(
            set(projected),
            {"delivery_timing_schema_version", *JOIN.DELIVERY_TIMING_POINTS},
        )

    def test_parallel_batch_waits_for_every_exact_child_and_ignores_foreign(self):
        parent = "att-parent"
        self.jobs.write_text(
            row("open", "att-a", parent, "a", "RAW_CHILD_SENTINEL")
            + row("open", "att-b", parent, "b")
            + row("open", "att-foreign", "att-other", "foreign"),
            encoding="utf-8",
        )

        def close_in_order() -> None:
            time.sleep(0.08)
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(row("done", "att-a", parent, "a"))
            time.sleep(0.14)
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(row("done", "att-b", parent, "b"))

        thread = threading.Thread(target=close_in_order)
        thread.start()
        started = time.monotonic()
        receipt = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id=parent,
            interval=0.02,
            timeout=2,
            liveness_command=[str(self.live)],
        )
        thread.join(timeout=2)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.18)
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(
            {child["attempt_id"] for child in receipt["children"]},
            {"att-a", "att-b"},
        )
        self.assertEqual(
            {child["required_action"] for child in receipt["children"]},
            {"inspect-done-failure"},
        )
        self.assertNotIn("RAW_CHILD_SENTINEL", json.dumps(receipt))

    def test_route_snapshot_excludes_same_parent_foreign_route_and_latest_advance(self):
        parent = "att-parent"
        route_a = row("open", "att-a", parent, "a", process_metadata={
            "route_id": "rt-a", "route_hash": "sha256:a",
        })
        route_b = row("open", "att-b", parent, "b", process_metadata={
            "route_id": "rt-b", "route_hash": "sha256:b",
        })
        advanced = row("done", "att-a", parent, "a", process_metadata={
            "route_id": "rt-b", "route_hash": "sha256:b",
        })
        self.jobs.write_text(route_a + route_b + advanced, encoding="utf-8")
        selected = JOIN.current_children(
            self.jobs, parent, route_id="rt-a", route_hash="sha256:a"
        )
        self.assertEqual([child.attempt_id for child in selected], [])
        selected = JOIN.current_children(
            self.jobs, parent, route_id="rt-b", route_hash="sha256:b"
        )
        self.assertEqual({child.attempt_id for child in selected}, {"att-a", "att-b"})

    def test_partition_uses_launch_fence_for_never_started_terminal_rows(self):
        parent = "att-parent"
        never_started = row("done", "att-never", parent, "never").replace(
            "launch_outcome=never-launched", "launch_claimed=0,launch_outcome="
        )
        self.jobs.write_text(never_started, encoding="utf-8")
        child = JOIN.current_children(self.jobs, parent)[0]
        partition = JOIN.partition_runtime_wait_children(
            self.jobs, parent, [child], {child.attempt_id}
        )
        self.assertEqual(partition.joinable, frozenset())
        self.assertEqual(partition.unstarted, frozenset())

        staged = self.jobs.with_name("jobs.claimed")
        claimed = never_started.replace("launch_claimed=0", "launch_claimed=1")
        staged.write_text(claimed, encoding="utf-8")
        os.replace(staged, self.jobs)
        child = JOIN.current_children(self.jobs, parent)[0]
        partition = JOIN.partition_runtime_wait_children(
            self.jobs, parent, [child], {child.attempt_id}
        )
        self.assertEqual(partition.unstarted, frozenset())
        self.assertEqual(partition.joinable, frozenset({"att-never"}))

        staged.write_text(claimed.replace("\tdone\t", "\topen\t"), encoding="utf-8")
        os.replace(staged, self.jobs)
        child = JOIN.current_children(self.jobs, parent)[0]
        partition = JOIN.partition_runtime_wait_children(
            self.jobs, parent, [child], {child.attempt_id}
        )
        self.assertEqual(partition.unstarted, frozenset({"att-never"}))
        self.assertEqual(partition.joinable, frozenset())

    def test_terminal_liveness_resumes_for_typed_harvest(self):
        terminal = self.root / "terminal.sh"
        terminal.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        terminal.chmod(0o755)
        self.jobs.write_text(
            row(
                "open",
                "att-a",
                "att-parent",
                "a",
                launch_outcome="reaped-before-publish",
            ),
            encoding="utf-8",
        )
        receipt = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id="att-parent",
            interval=0.02,
            timeout=1,
            liveness_command=[str(terminal)],
        )
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["children"][0]["reason"], "terminal-observed")
        self.assertEqual(receipt["children"][0]["required_action"], "complete-open")
        self.assertEqual(
            JOIN.pending_attempt_ids(
                JOIN.current_children(self.jobs, "att-parent")
            ),
            set(),
        )

    def test_running_registry_state_is_probed_as_open(self):
        probe = self.root / "probe.sh"
        probe.write_text(
            "#!/bin/sh\nawk -F '\\t' '$2 == \"open\" { found=1 } END { exit(found ? 3 : 9) }' \"$1\"\n",
            encoding="utf-8",
        )
        probe.chmod(0o755)
        self.jobs.write_text(
            row(
                "running",
                "att-a",
                "att-parent",
                "a",
                launch_outcome="reaped-before-publish",
            ),
            encoding="utf-8",
        )
        receipt = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id="att-parent",
            interval=0.02,
            timeout=1,
            liveness_command=[str(probe)],
        )
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["children"][0]["reason"], "terminal-observed")

    def test_done_row_waits_for_exact_process_to_exit(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        def stop_process() -> None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

        self.addCleanup(stop_process)
        raw = Path(f"/proc/{proc.pid}/stat").read_text(encoding="utf-8")
        start = raw[raw.rfind(")") + 2 :].split()[19]
        process_metadata = {
            "pid": str(proc.pid),
            "pid_start": start,
            "pgid": str(proc.pid),
            "pid_observer_ns": os.readlink("/proc/self/ns/pid"),
        }
        self.jobs.write_text(
            row(
                "done",
                "att-a",
                "att-parent",
                "a",
                process_metadata=process_metadata,
            ),
            encoding="utf-8",
        )
        draining = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id="att-parent",
            interval=0.02,
            timeout=0.08,
            liveness_command=[str(self.live)],
        )
        self.assertEqual(draining["state"], "timeout")
        self.assertEqual(draining["children"][0]["reason"], "process-alive")
        proc.terminate()
        proc.wait(timeout=5)
        ready = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id="att-parent",
            interval=0.02,
            timeout=1,
            liveness_command=[str(self.live)],
        )
        self.assertEqual(ready["state"], "ready")

    def test_committed_marker_waits_for_live_descendant_cleanup_then_delivers_success(self):
        """A real live descendant is a cleanup obligation, never a failed PASS."""
        attempt = unique_attempt_id("att-residue-marker")
        self.marker_delivery_fixture(attempt)
        residue = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=dict(os.environ, AGENT_DISPATCH_ATTEMPT_ID=attempt),
            start_new_session=True,
        )
        self.addCleanup(lambda: (residue.kill(), residue.wait(timeout=5)))
        leader = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        identity = D.process_launch_identity(leader.pid)
        leader.wait(timeout=10)
        # Wait for the residue subprocess to be observable; the bound covers
        # its interpreter startup under load, not the scan under test.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if D.attempt_tagged_descendants({"attempt_id": attempt, **identity}).state == "populated":
                break
            time.sleep(0.1)
        fields = self.jobs.read_text().strip().split("\t")
        fields[1] = "done"
        fields[5] = (
            fields[5].replace(",launch_outcome=never-launched", "")
            + ",parent_attempt_id=att-parent,launch_lifecycle=detached,"
            + "failure_class=pass,note=completed-marker,"
            + ",".join(f"{k}={v}" for k, v in identity.items())
        )
        self.jobs.write_text("\t".join(fields) + "\n")
        before = self.jobs.read_bytes()
        marker_bytes = (self.root / "execute.1.json").read_bytes()
        observed = D.observed_attempt_liveness("done", D.parse_registry_metadata(fields[5]),
                                               terminal_receipt_gate=True)
        self.assertEqual(observed.process_reason, "attempt-descendant-live", observed)
        held = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                               interval=0.02, timeout=0.1)
        self.assertEqual(held["state"], "timeout", held)
        self.assertEqual(held["children"][0]["readiness"], "pending")
        self.assertEqual(held["children"][0]["reason"], "process-alive")
        self.assertEqual(self.jobs.read_bytes(), before)
        # The execution boundary finishes cleanup; no new attempt or marker is needed.
        residue.terminate()
        residue.wait(timeout=5)
        ready = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                                interval=0.02, timeout=1)
        self.assertEqual(ready["state"], "ready", ready)
        self.assertEqual(ready["children"][0]["reason"], "registry-closed")
        delivered = JOIN.receipt_with_delivery_observability(ready, jobs=self.jobs)
        self.assertEqual(delivered["delivery_classification"], "success", delivered)
        self.assertEqual(delivered["children"][0]["required_action"], "advance-completed")
        self.assertEqual(self.jobs.read_bytes(), before)
        self.assertEqual((self.root / "execute.1.json").read_bytes(), marker_bytes)

    def test_done_namespace_local_row_polls_until_post_exit_receipt_is_complete(self):
        attempt = "att-namespace-receipt"
        parent = "att-parent"
        metadata = {
            "pid": "999999",
            "pid_start": D.process_start_ticks(os.getpid()),
            "pgid": "999999",
            "pid_scope": "namespace-local",
            "pid_ns": os.readlink("/proc/self/ns/pid"),
            "pid_observer_ns": os.readlink("/proc/self/ns/pid"),
        }
        self.jobs.write_text(
            row("done", attempt, parent, "a", process_metadata=metadata),
            encoding="utf-8",
        )

        def publish_receipt() -> None:
            time.sleep(0.12)
            complete = dict(
                metadata,
                launch_lifecycle="foreground-scoped",
                launch_outcome="governed-process-reaped",
                group_reap_proof="pgid-empty-v1",
                group_reap_pgid="999999",
            )
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(row("done", attempt, parent, "a", process_metadata=complete))

        thread = threading.Thread(target=publish_receipt)
        thread.start()
        started = time.monotonic()
        receipt = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id=parent,
            interval=0.02,
            timeout=1,
            liveness_command=[str(self.live)],
        )
        thread.join(timeout=1)
        self.assertGreaterEqual(time.monotonic() - started, 0.1)
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["children"][0]["reason"], "registry-closed")

    def test_open_namespace_terminal_envelope_cannot_bypass_receipt_gate(self):
        attempt = "att-open-namespace-receipt"
        parent = "att-parent"
        log = self.root / "worker.codex.jsonl"
        log.write_text(
            "\n".join(json.dumps(event) for event in [
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": "artifact: -\nverdict: PASS\nblocker: none",
                    },
                },
                {"type": "turn.completed"},
            ]) + "\n",
            encoding="utf-8",
        )
        namespace = os.readlink("/proc/self/ns/pid")
        metadata = {
            "pid": "999999",
            "pid_start": D.process_start_ticks(os.getpid()),
            "pgid": "999999",
            "pid_scope": "namespace-local",
            "pid_ns": namespace,
            "pid_observer_ns": namespace,
            "log_file": str(log),
        }
        self.jobs.write_text(
            row("open", attempt, parent, "a", process_metadata=metadata),
            encoding="utf-8",
        )
        blocked = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id=parent,
            interval=0.02,
            timeout=0.08,
            liveness_command=[str(self.live)],
        )
        self.assertEqual(blocked["state"], "timeout")
        self.assertEqual(blocked["children"][0]["reason"], "process-unverifiable")

        complete = dict(
            metadata,
            launch_lifecycle="foreground-scoped",
            launch_outcome="governed-process-reaped",
            group_reap_proof="pgid-empty-v1",
            group_reap_pgid="999999",
        )
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(row("open", attempt, parent, "a", process_metadata=complete))
        ready = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id=parent,
            interval=0.02,
            timeout=0.5,
            liveness_command=[str(self.live)],
        )
        self.assertEqual(ready["state"], "ready")
        self.assertEqual(ready["children"][0]["reason"], "terminal-observed")

    def test_open_namespace_terminal_probe_cannot_bypass_receipt_gate(self):
        terminal = self.root / "terminal.sh"
        terminal.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        terminal.chmod(0o755)
        namespace = os.readlink("/proc/self/ns/pid")
        metadata = {
            "pid": "999999",
            "pid_start": "42",
            "pgid": "999999",
            "pid_scope": "namespace-local",
            "pid_ns": namespace,
            "pid_observer_ns": namespace,
        }
        self.jobs.write_text(
            row(
                "open",
                "att-open-namespace-probe",
                "att-parent",
                "a",
                process_metadata=metadata,
            ),
            encoding="utf-8",
        )
        receipt = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id="att-parent",
            interval=0.02,
            timeout=0.08,
            liveness_command=[str(terminal)],
        )
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(
            receipt["children"][0]["reason"], "process-unverifiable"
        )

    def test_done_namespace_local_row_with_partial_receipt_stays_pending(self):
        metadata = {
            "pid": "999999",
            "pid_start": "42",
            "pgid": "999999",
            "pid_scope": "namespace-local",
            "pid_ns": os.readlink("/proc/self/ns/pid"),
            "pid_observer_ns": os.readlink("/proc/self/ns/pid"),
            "launch_outcome": "governed-process-reaped",
        }
        self.jobs.write_text(
            row(
                "done",
                "att-partial-receipt",
                "att-parent",
                "a",
                process_metadata=metadata,
            ),
            encoding="utf-8",
        )
        receipt = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id="att-parent",
            interval=0.02,
            timeout=0.08,
            liveness_command=[str(self.live)],
        )
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(receipt["children"][0]["reason"], "process-unverifiable")

    def test_timeout_is_one_bounded_receipt(self):
        self.jobs.write_text(
            row("open", "att-a", "att-parent", "a", "RAW_TIMEOUT_SENTINEL"),
            encoding="utf-8",
        )
        receipt = JOIN.join_batch(
            jobs=self.jobs,
            parent_attempt_id="att-parent",
            interval=0.02,
            timeout=0.08,
            liveness_command=[str(self.live)],
        )
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(receipt["children"][0]["readiness"], "pending")
        self.assertNotIn("RAW_TIMEOUT_SENTINEL", json.dumps(receipt))

    def test_unexpected_join_failure_is_still_one_typed_receipt(self):
        # Regression for the 2026-08-14 candidate 2 supervisor-join death: a
        # non-JoinContractError escaped main(), so the supervisor read an empty
        # stdout and could only report `join-receipt-json-invalid`.
        self.jobs.write_text(row("open", "att-a", "att-parent", "a"), encoding="utf-8")
        with mock.patch.object(
            JOIN, "join_batch", side_effect=RuntimeError("boom-raw-detail")
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = JOIN.main(
                    ["--jobs", str(self.jobs), "--parent-attempt-id", "att-parent"]
                )
        self.assertEqual(code, 69)
        receipt = json.loads(out.getvalue())
        self.assertEqual(receipt["state"], "contract-error")
        self.assertEqual(receipt["parent_attempt_id"], "att-parent")
        self.assertEqual(receipt["reason"], "join-internal-error-RuntimeError")
        self.assertEqual(receipt["children"], [])
        self.assertNotIn("boom-raw-detail", out.getvalue())

    def test_unexpected_join_failure_exits_typed_as_a_subprocess(self):
        # The supervisor consumes this over a pipe: stdout must be exactly one
        # JSON receipt and the exit code must stay inside the join protocol.
        self.jobs.write_text(row("open", "att-a", PARENT_ATTEMPT, "a"), encoding="utf-8")
        harness = (
            "import importlib.util,sys\n"
            "spec=importlib.util.spec_from_file_location('j',%r)\n"
            "m=importlib.util.module_from_spec(spec)\n"
            "sys.modules['j']=m\n"
            "spec.loader.exec_module(m)\n"
            "def boom(**kwargs):\n"
            "    raise ValueError('boom-raw-detail')\n"
            "m.join_batch=boom\n"
            "raise SystemExit(m.main(sys.argv[1:]))\n"
            % str(HERE / "dispatch_completion_join.py")
        )
        result = subprocess.run(
            [sys.executable, "-c", harness,
             "--jobs", str(self.jobs), "--parent-attempt-id", PARENT_ATTEMPT],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 69, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["reason"], "join-internal-error-ValueError")
        self.assertNotIn("boom-raw-detail", result.stdout)

    def test_expected_attempt_set_fails_closed(self):
        self.jobs.write_text(row("done", "att-a", "att-parent", "a"), encoding="utf-8")
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.join_batch(
                jobs=self.jobs,
                parent_attempt_id="att-parent",
                expected_attempts={"att-a", "att-missing"},
                liveness_command=[str(self.live)],
            )

    def test_resource_wait_long_silent_runtime_receipt_and_exact_returning_turn_ack(self):
        import dispatch_resource_wait as RESOURCE
        from types import SimpleNamespace
        path = self.root / "state.json"
        args = SimpleNamespace(parent_attempt_id="att-parent", route_id="rt-resource",
                               route_hash="sha256:route", jobs=str(self.jobs))
        control = SimpleNamespace(thread_id="same-native", pending=lambda: False)
        run = {"run_id":"long", "pid":123, "starttime":"100", "command":["approved"],
               "route":"/exact", "node":"full-run", "jobs":str(self.jobs),
               "owner_wait":{"parent_attempt_id":"att-parent"}, "status":"running", "sentinel":"/exit"}
        armed = {"node":"full-run", "successors":["run-verify"]}
        stage = {"state":"RUNNING"}
        polls, virtual_seconds, events = [], [], []
        def poll(*_):
            polls.append(1)
            if len(polls) == 3:
                run.update(status="succeeded", exit_code=0)
                stage.update(state="STAGE_SUCCEEDED", evidence={"resource_sha256":RESOURCE.RESUME.row_digest(run)})
        sup = SimpleNamespace(poll_once=poll,read_resource_watches=lambda *_: [armed],
            resource_evidence=lambda _: {"terminal":run["status"]=="succeeded",
                                         "quiescent":run["status"]=="succeeded",
                                         "succeeded":run["status"]=="succeeded",
                                         "liveness":"exited" if run["status"]=="succeeded" else "working",
                                         "reason":None if run["status"]=="succeeded" else "resource-still-running",
                                         "exit_code":0 if run["status"]=="succeeded" else None},
            artifact_evidence=lambda _: {"checked":True,"missing":[]},
            runner=lambda: SimpleNamespace(read_sentinel=lambda _:0))
        ledger = SimpleNamespace(state=lambda: {"nodes":{"full-run":stage}})
        ctx = (sup, {}, ledger, [(armed,run)])
        JOIN.write_supervisor_state(path,"att-parent",set(),phase="running-turn")
        with mock.patch.object(RESOURCE,"context",return_value=ctx), \
             mock.patch.object(RESOURCE.RESUME,"supervisor_alive",return_value=True):
            prompt = RESOURCE.wait(args,path,control,set(),events.append,sleep=lambda _:virtual_seconds.append(4000))
            self.assertEqual(sum(virtual_seconds),8000)
            self.assertEqual(len(polls),3)
            self.assertEqual(len(events),1)
            self.assertIn('"verification_pass":false',prompt)
            state = JOIN.read_supervisor_phase_state(path,"att-parent")
            self.assertEqual(state.delivered_attempt_ids,frozenset())
            self.assertIsNone(state.outbox)
            self.assertEqual(state.resource["session_id"],"same-native")
            receipt = state.resource["outbox"]["receipt_id"]
            original = path.read_bytes()
            self.assertEqual(RESOURCE.wait(args,path,control,set(),events.append),prompt)
            self.assertEqual(path.read_bytes(),original)
            self.assertEqual(len(polls),3)
            JOIN.begin_supervisor_turn(path,"att-parent",set())
            self.assertEqual(RESOURCE.pending_prompt(path,"att-parent"),prompt)
            self.assertFalse(RESOURCE.acknowledge(path,"att-parent","resource-stale"))
            self.assertIsNotNone(JOIN.read_supervisor_phase_state(path,"att-parent").resource["outbox"])
            self.assertTrue(RESOURCE.acknowledge(path,"att-parent",receipt))
            self.assertFalse(RESOURCE.acknowledge(path,"att-parent",receipt))
            self.assertIsNone(RESOURCE.wait(args,path,control,set(),events.append))
            self.assertEqual(len(polls),3)

    def test_resource_receipt_zero_exit_guidance_preserves_typed_outcome_on_replay(self):
        import dispatch_resource_wait as RESOURCE
        from types import SimpleNamespace

        args = SimpleNamespace(parent_attempt_id="att-parent", route_id="rt-resource",
                               route_hash="sha256:route", jobs=str(self.jobs))
        control = SimpleNamespace(thread_id="same-native", pending=lambda: False)
        for outcome in ("needs-attention", "succeeded"):
            with self.subTest(outcome=outcome):
                path = self.root / (outcome + "-zero-exit.json")
                succeeded = outcome == "succeeded"
                run = {"run_id": "zero-exit", "pid": 123, "starttime": "100",
                       "command": ["approved"], "route": "/exact", "node": "full-run",
                       "jobs": str(self.jobs), "owner_wait": {"parent_attempt_id": "att-parent"},
                       "status": "succeeded" if succeeded else "failed", "exit_code": 0,
                       "sentinel": "/exit", "failure_class": None if succeeded else "declared-output-pending"}
                armed = {"node": "full-run", "successors": ["run-verify"]}
                evidence = {"terminal": True, "quiescent": True, "succeeded": succeeded,
                            "liveness": "exited", "exit_code": 0}
                sup = SimpleNamespace(poll_once=lambda *_: None,
                    read_resource_watches=lambda *_: [armed],
                    resource_evidence=lambda _: dict(evidence),
                    artifact_evidence=lambda _: {"checked": True,
                                                "missing": [] if succeeded else ["result.json"]},
                    runner=lambda: SimpleNamespace(read_sentinel=lambda _: 0))
                ledger = SimpleNamespace(state=lambda: {"nodes": {"full-run": {"state": "RUNNING"}}})
                ctx = (sup, {}, ledger, [(armed, run)])
                JOIN.write_supervisor_state(path, "att-parent", set(), phase="running-turn")
                with mock.patch.object(RESOURCE, "context", return_value=ctx), \
                     mock.patch.object(RESOURCE.RESUME, "supervisor_alive", return_value=True), \
                     mock.patch.object(RESOURCE, "resource_execution_succeeded", return_value=succeeded):
                    prompt = RESOURCE.wait(args, path, control, set(), lambda _: None,
                        sleep=lambda _: self.fail("settled receipt must return immediately"))
                    before = path.read_bytes()
                    state = JOIN.read_supervisor_phase_state(path, "att-parent")
                    receipt = state.resource["outbox"]["receipt"]
                    self.assertEqual((receipt["state"], receipt["exit_code"]), (outcome, 0))
                    self.assertFalse(receipt["verification_pass"])
                    self.assertFalse(receipt["workflow_complete"])
                    self.assertEqual(RESOURCE.pending_prompt(path, "att-parent"), prompt)
                    self.assertEqual(path.read_bytes(), before)
                    if succeeded:
                        self.assertIn("The payload completed successfully.", prompt)
                    else:
                        self.assertNotIn("The payload completed successfully.", prompt)
                        self.assertIn("no user prohibition", prompt)

    def test_resource_receipt_binds_the_row_its_observation_settled(self):
        # rt-a87cfd349fd0aada: the row was read while still running, the terminal
        # observation settled it, and a receipt bound to the earlier row failed
        # its own delivery check, ending the parked owner's supervisor.
        import dispatch_resource_wait as RESOURCE
        from types import SimpleNamespace

        args = SimpleNamespace(parent_attempt_id="att-parent", route_id="rt-resource",
                               route_hash="sha256:route", jobs=str(self.jobs))
        control = SimpleNamespace(thread_id="same-native", pending=lambda: False)
        path = self.root / "settled-during-look.json"
        running = {"run_id": "host-run", "pid": 123, "starttime": "100", "command": ["approved"],
                   "route": "/exact", "node": "host-run", "jobs": str(self.jobs),
                   "owner_wait": {"parent_attempt_id": "att-parent"}, "status": "running",
                   "sentinel": "/exit"}
        settled = dict(running, status="succeeded", exit_code=0, ended_at=1.0,
                       workflow_state="STAGE_SUCCEEDED", failure_class=None,
                       liveness_reason="process-absent")
        registry = {"row": running}
        armed = {"node": "host-run", "successors": ["test"]}

        def observe(_armed):
            registry["row"] = settled  # the observation persists the terminal row
            return {"terminal": True, "quiescent": True, "succeeded": True, "liveness": "exited",
                    "exit_code": 0, "resource_sha256": RESOURCE.RESUME.row_digest(settled)}

        sup = SimpleNamespace(poll_once=lambda *_: None, read_resource_watches=lambda *_: [armed],
                              resource_evidence=observe,
                              artifact_evidence=lambda _: {"checked": True, "missing": []},
                              runner=lambda: SimpleNamespace(read_sentinel=lambda _: 0))
        ledger = SimpleNamespace(state=lambda: {"nodes": {"host-run": {"state": "RUNNING"}}})
        sleeps = []
        JOIN.write_supervisor_state(path, "att-parent", set(), phase="running-turn")
        with mock.patch.object(RESOURCE, "context",
                               side_effect=lambda *_: (sup, {}, ledger, [(armed, dict(registry["row"]))])), \
                mock.patch.object(RESOURCE, "resource_execution_succeeded", return_value=True):
            prompt = RESOURCE.wait(args, path, control, set(), lambda _: None, sleep=sleeps.append)
        receipt = JOIN.read_supervisor_phase_state(path, "att-parent").resource["outbox"]["receipt"]
        self.assertEqual(receipt["resource_sha256"], RESOURCE.RESUME.row_digest(settled))
        self.assertEqual((receipt["state"], receipt["exit_code"]), ("succeeded", 0))
        self.assertIn("The payload completed successfully.", prompt)
        self.assertEqual(len(sleeps), 1)  # one more look, not an ended supervisor

    def test_unacknowledged_attention_receipt_survives_its_row_settling(self):
        # An attention receipt describes a row that is not settled yet. The row settles before
        # the owner acknowledges it; reading it at a turn start or after a supervisor restart
        # must not end the supervisor on its own receipt.
        import dispatch_resource_wait as RESOURCE
        from types import SimpleNamespace

        args = SimpleNamespace(parent_attempt_id="att-parent", route_id="rt-resource",
                               route_hash="sha256:route", jobs=str(self.jobs))
        control = SimpleNamespace(thread_id="same-native", pending=lambda: False)
        path = self.root / "attention-then-settled.json"
        running = {"run_id": "host-run", "pid": 123, "starttime": "100", "command": ["approved"],
                   "route": "/exact", "node": "host-run", "jobs": str(self.jobs),
                   "owner_wait": {"parent_attempt_id": "att-parent"}, "status": "running",
                   "sentinel": "/exit"}
        settled = dict(running, status="succeeded", exit_code=0, ended_at=1.0,
                       workflow_state="STAGE_SUCCEEDED", failure_class=None,
                       liveness_reason="process-absent")
        registry = {"row": running}
        observation = {"evidence": {"terminal": False, "reason": "fixture-reaping", "liveness": "reaping"}}
        armed = {"node": "host-run", "successors": ["test"]}
        sup = SimpleNamespace(poll_once=lambda *_: None, read_resource_watches=lambda *_: [armed],
                              resource_evidence=lambda _: dict(observation["evidence"]),
                              artifact_evidence=lambda _: {"checked": True, "missing": []},
                              runner=lambda: SimpleNamespace(read_sentinel=lambda _: 0))
        ledger = SimpleNamespace(state=lambda: {"nodes": {"host-run": {"state": "RUNNING"}}})
        JOIN.write_supervisor_state(path, "att-parent", set(), phase="running-turn")
        fail_sleep = lambda _: self.fail("a ready receipt must not wait")
        with mock.patch.object(RESOURCE, "context",
                               side_effect=lambda *_: (sup, {}, ledger, [(armed, dict(registry["row"]))])), \
                mock.patch.object(RESOURCE, "resource_execution_succeeded", return_value=True):
            prompt = RESOURCE.wait(args, path, control, set(), lambda _: None, sleep=fail_sleep)
            attention = JOIN.read_supervisor_phase_state(path, "att-parent").resource["outbox"]
            self.assertEqual(attention["receipt"]["reason"], RESOURCE.NONTERMINAL_RESOURCE_REASON)
            registry["row"] = settled
            observation["evidence"] = {"terminal": True, "quiescent": True, "succeeded": True,
                                       "liveness": "exited", "exit_code": 0,
                                       "resource_sha256": RESOURCE.RESUME.row_digest(settled)}
            # A turn start still delivers the attention receipt it is about to acknowledge.
            self.assertEqual(RESOURCE.pending_prompt(path, "att-parent", args, control), prompt)
            # A restarted supervisor takes it back and describes the settled row instead.
            prompt = RESOURCE.wait(args, path, control, set(), lambda _: None, sleep=fail_sleep)
        box = JOIN.read_supervisor_phase_state(path, "att-parent").resource["outbox"]
        self.assertNotEqual(box["receipt_id"], attention["receipt_id"])
        self.assertEqual((box["receipt"]["state"], box["receipt"]["exit_code"]), ("succeeded", 0))
        self.assertEqual(box["receipt"]["resource_sha256"], RESOURCE.RESUME.row_digest(settled))
        self.assertIn("The payload completed successfully.", prompt)
        self.assertEqual(JOIN.read_supervisor_phase_state(path, "att-parent").resource["delivered"], [])
        # A receipt whose owner identity changed is still refused.
        control.thread_id = "foreign-native"
        with self.assertRaisesRegex(JOIN.JoinContractError, "resource-outbox-binding-changed"):
            with mock.patch.object(RESOURCE, "context",
                                   side_effect=lambda *_: (sup, {}, ledger, [(armed, dict(registry["row"]))])):
                RESOURCE.pending_prompt(path, "att-parent", args, control)

    def test_resource_correction_and_attention_never_become_model_child_success(self):
        import dispatch_resource_wait as RESOURCE
        from types import SimpleNamespace
        args = SimpleNamespace(parent_attempt_id="att-parent", route_id="rt-resource", route_hash="hash", jobs=str(self.jobs))
        for reason in ("cancelled","failed","unknown","lostwatch"):
            with self.subTest(reason=reason):
                path = self.root / (reason + ".json")
                row = {"run_id":"run", "pid":123, "starttime":"100", "command":["approved"],
                       "node":"full-run", "owner_wait":{}, "status":"failed", "cancel_requested":reason=="cancelled"}
                stage = {"state":"RUNNING" if reason=="lostwatch" else "FAILED_RETRYABLE"}
                observation = {"terminal":False, "reason":"fixture-observation-unknown", "liveness":"unknown"}
                armed = {"node":"full-run"}
                sup = SimpleNamespace(poll_once=mock.Mock(), resource_evidence=lambda _: dict(observation),
                    artifact_evidence=lambda _: {"missing":[]}, read_resource_watches=lambda *_: [armed],
                    runner=lambda:SimpleNamespace(read_sentinel=lambda _:None))
                ledger = SimpleNamespace(state=lambda:{"nodes":{"full-run":stage}})
                ctx = (sup,{},ledger,[(armed,row)])
                control = SimpleNamespace(thread_id="same-native", pending=lambda:True)
                # Normal begin-turn/start_binding precede the resource request.
                # A pending correction must preserve that already-bound state.
                with JOIN._supervisor_state_lock(path):
                    JOIN._write_supervisor_state_unlocked(path,"att-parent",set(),phase="running-turn",
                        resource={"session_id":"same-native","delivered":[],"outbox":None})
                original_state = path.read_bytes()
                with mock.patch.object(RESOURCE,"context",return_value=ctx), \
                     mock.patch.object(RESOURCE.RESUME,"supervisor_alive",return_value=reason!="lostwatch"), \
                     mock.patch.object(RESOURCE,"admit_controller_launch") as admit:
                    prompt = RESOURCE.wait(args,path,control,set(),lambda _:None)
                    self.assertIn("pending user correction",prompt)
                    self.assertEqual(sup.poll_once.call_count,0)
                    admit.assert_not_called()
                    self.assertEqual(path.read_bytes(),original_state)
                    self.assertIsNone(JOIN.read_supervisor_phase_state(path,"att-parent").resource["outbox"])
                    control.pending = lambda:False
                    prompt = RESOURCE.wait(args,path,control,set(),lambda _:None)
                    state = JOIN.read_supervisor_phase_state(path,"att-parent")
                    key = RESOURCE.resource_key(row)
                    attention_id = RESOURCE.resource_attention_delivery_key(key)
                    self.assertEqual(state.resource["outbox"]["receipt"]["successors"],[])
                    self.assertFalse(state.resource["outbox"]["receipt"]["verification_pass"])
                    self.assertEqual(state.resource["outbox"]["receipt"]["resource_key"],key)
                    self.assertEqual(state.resource["outbox"]["receipt"]["reason"],
                                     RESOURCE.NONTERMINAL_RESOURCE_REASON)
                    self.assertIsNone(state.resource["outbox"]["receipt"]["exit_code"])
                    self.assertEqual(state.delivered_attempt_ids,frozenset())
                    self.assertIn('"state":"cancelled"' if reason=="cancelled" else '"state":"needs-attention"',prompt)
                    receipt_id = state.resource["outbox"]["receipt_id"]
                    self.assertTrue(RESOURCE.acknowledge(path,"att-parent",receipt_id))
                    state = JOIN.read_supervisor_phase_state(path,"att-parent")
                    self.assertEqual(state.resource["delivered"],[attention_id])
                    self.assertNotIn(key,state.resource["delivered"])
                    self.assertTrue(JOIN.valid_resource_state(state.resource))

                    class WaitPaused(Exception):
                        pass
                    with self.assertRaises(WaitPaused):
                        RESOURCE.wait(args,path,control,set(),lambda _:None,
                                      sleep=lambda _:(_ for _ in ()).throw(WaitPaused()))
                    state = JOIN.read_supervisor_phase_state(path,"att-parent")
                    self.assertIsNone(state.resource["outbox"])
                    self.assertEqual(state.resource["delivered"],[attention_id])

                    # The same execution later becomes terminal and quiescent;
                    # its real result still travels through the resource-key ACK.
                    observation.update(terminal=True, quiescent=True, liveness="exited", exit_code=1)
                    with mock.patch.object(RESOURCE,"resource_execution_succeeded",return_value=False):
                        prompt = RESOURCE.wait(args,path,control,set(),lambda _:None,
                            sleep=lambda _:self.fail("terminal resource receipt must return immediately"))
                    state = JOIN.read_supervisor_phase_state(path,"att-parent")
                    self.assertIn('"state":"cancelled"' if reason=="cancelled" else
                                  '"state":"needs-attention"',prompt)
                    self.assertEqual(state.resource["outbox"]["key"],key)
                    self.assertEqual(state.resource["outbox"]["receipt"]["exit_code"],1)
                    control.thread_id="foreign-native"
                    with self.assertRaisesRegex(JOIN.JoinContractError,"resource-outbox-binding-changed"):
                        RESOURCE.wait(args,path,control,set(),lambda _:None)
                    control.thread_id="same-native"
                    self.assertTrue(RESOURCE.acknowledge(path,"att-parent",
                                                         state.resource["outbox"]["receipt_id"]))
                    state = JOIN.read_supervisor_phase_state(path,"att-parent")
                    self.assertIn(attention_id,state.resource["delivered"])
                    self.assertIn(key,state.resource["delivered"])

    def test_resource_context_keeps_owner_session_route_jobs_and_original_body_together(self):
        import copy
        import dispatch_resource_wait as RESOURCE
        import owner_route_binding as OWNER
        from types import SimpleNamespace
        jobs = self.jobs
        jobs.write_text("")
        path = self.root / "route.json"
        route = {"route_id":"rt-resource","route_hash":"sha256:route",
                 "nodes":[{"id":"full-run","kind":"resource-runner"}]}
        path.write_text(json.dumps(route))
        registry = self.root / "resources.json"
        args = SimpleNamespace(jobs=str(jobs),route_file=str(path),route_id="rt-resource",
                               route_hash="sha256:route",parent_attempt_id="att-parent")
        control = SimpleNamespace(thread_id="same-native")
        owner = {"parent_attempt_id":"att-parent","session_id":"same-native","route_id":"rt-resource",
                 "route_hash":"sha256:route","jobs":str(jobs),"owner_pid":444,"owner_start":"200"}
        row = {"run_id":"approved","pid":555,"starttime":"201","command":["approved-command"],
               "command_hash":"a"*64,"launch_argv":["wrapper","approved-command"],"process_group":555,
               "route":str(path),"node":"full-run","jobs":str(jobs),"parent_attempt_id":"att-parent",
               "resource_policy":"supervised-owner","owner_wait":owner}
        armed = {"predecessor_kind":"resource","predecessor_id":"approved","resource_registry":str(registry),
                 "node":"full-run","route_id":"rt-resource","route_hash":"sha256:route",
                 "route_file":str(path),"jobs":str(jobs),"successor_external":True,"successor_command":None,
                 "resource_binding":RESOURCE.resource_legacy_body_digest(row)}
        parent = SimpleNamespace(status="open",raw="time\topen\t/repo\t/wt\towner\tmeta",
                                 metadata={"pid":"555","pid_start":"300",
                                           "owner_identity_lineage":"444:200"})
        sup = SimpleNamespace(load_route=lambda _: route, ledger_for=lambda *_:SimpleNamespace(root=self.root/"ledger"),
                              resource_predecessors=lambda *_: [(armed,row)],
                              resource_watch_key=lambda record: (
                                  record.get("node"),
                                  str(Path(record.get("resource_registry") or "").resolve(strict=False)),
                                  record.get("predecessor_id")))
        binding = SimpleNamespace(route_file=str(path),route_id="rt-resource",route_hash="sha256:route")
        def write(value): registry.write_text(json.dumps({"runs":{"approved":value}}))
        write(row)
        with mock.patch.object(RESOURCE,"supervisor",return_value=sup), \
             mock.patch.object(OWNER,"resolve_owner_route_lifecycle",return_value=(binding,"bound")), \
             mock.patch.object(OWNER,"_owner_row_proof"), \
             mock.patch.object(RESOURCE.JOIN,"exact_attempt_row",return_value=parent):
            self.assertEqual(len(RESOURCE.context(args,control)[3]),1)
            for field,value in (("session_id","foreign-native"),("route_hash","foreign-hash"),
                                ("jobs",str(self.root/"foreign-jobs")),("owner_start","201"),
                                ("owner_pid",222)):
                bad = copy.deepcopy(row)
                bad["owner_wait"][field]=value
                write(bad)
                with self.assertRaisesRegex(JOIN.JoinContractError,"resource-owner-binding-invalid"):
                    RESOURCE.context(args,control)
            for field,value in (("command",["foreign-command"]),("pid",True),("node","foreign-node")):
                bad = copy.deepcopy(row)
                bad[field]=value
                write(bad)
                with self.assertRaisesRegex(JOIN.JoinContractError,"resource-owner-binding-invalid"):
                    RESOURCE.context(args,control)
            write(row)
            armed["successor_command"]=["would-spawn-model"]
            with self.assertRaisesRegex(JOIN.JoinContractError,"resource-owner-binding-invalid"):
                RESOURCE.context(args,control)

    def _observer_fixture(self, observer_extra=None):
        """A running supervised-owner primary plus an auxiliary observer of it, one registry."""
        import dispatch_resource_wait as RESOURCE
        from types import SimpleNamespace
        registry = self.root / "resources.json"
        owner = {"parent_attempt_id": "att-parent"}
        primary = {"run_id": "primary", "pid": 123, "starttime": "100", "command": ["train"],
                   "route": "/exact", "node": "full-run", "jobs": str(self.jobs),
                   "owner_wait": owner, "resource_policy": "supervised-owner", "status": "running"}
        observer = {"run_id": "watch", "pid": 124, "starttime": "101", "command": ["watch"],
                    "route": "/exact", "node": "full-run", "jobs": str(self.jobs),
                    "owner_wait": owner, "resource_policy": "observer", "observer_of": "primary",
                    "status": "running", **(observer_extra or {})}
        registry.write_text(json.dumps({"runs": {"primary": primary, "watch": observer}}))
        armed = {"node": "full-run", "predecessor_id": "primary", "resource_registry": str(registry)}
        state = {"watch": {"terminal": False, "reason": "resource-still-running", "liveness": "working"},
                 "primary": {"terminal": False, "reason": "resource-still-running", "liveness": "working"}}
        def evidence(item):
            value = dict(state[item["predecessor_id"]])
            if value.get("terminal"):
                row = json.loads(registry.read_text())["runs"][item["predecessor_id"]]
                value["resource_sha256"] = RESOURCE.RESUME.row_digest(row)
            return value
        polls = []
        sup = SimpleNamespace(poll_once=lambda *_: polls.append(1), resource_evidence=evidence,
            read_resource_watches=lambda *_: [armed], artifact_evidence=lambda _: {"missing": []},
            resource_predecessors=lambda *_: [(armed, primary)], reattach_resource_watch=lambda *_: None,
            runner=lambda: SimpleNamespace(read_sentinel=lambda _: None))
        ledger = SimpleNamespace(state=lambda: {"nodes": {"full-run": {"state": "RUNNING"}}})
        args = SimpleNamespace(parent_attempt_id="att-parent", route_id="rt-resource",
                               route_hash="sha256:route", jobs=str(self.jobs))
        control = SimpleNamespace(thread_id="same-native", pending=lambda: False)
        path = self.root / "state.json"
        JOIN.write_supervisor_state(path, "att-parent", set(), phase="running-turn")
        return SimpleNamespace(RESOURCE=RESOURCE, registry=registry, armed=armed, primary=primary,
                               observer=observer, state=state, sup=sup, ledger=ledger, args=args,
                               control=control, path=path, polls=polls,
                               ctx=(sup, {}, ledger, [(armed, primary)]))

    def test_observer_failure_reaches_the_waiting_owner_once_and_leaves_the_primary_alone(self):
        f = self._observer_fixture()
        RESOURCE = f.RESOURCE
        class Paused(Exception):
            pass
        def pause(_):
            raise Paused()
        primary_before = json.dumps(f.primary, sort_keys=True)
        with mock.patch.object(RESOURCE, "context", return_value=f.ctx), \
             mock.patch.object(RESOURCE.RESUME, "supervisor_alive", return_value=True):
            # A clean or unknown observer ends nobody's wait: the owner keeps waiting.
            for observation in ({"terminal": True, "succeeded": True, "exit_code": 0, "quiescent": None},
                                {"terminal": False, "reason": "resource-observation-unsettled", "liveness": "unknown"}):
                f.state["watch"] = observation
                with self.assertRaises(Paused):
                    RESOURCE.wait(f.args, f.path, f.control, set(), lambda _: None, sleep=pause)
                self.assertIsNone(JOIN.read_supervisor_phase_state(f.path, "att-parent").resource["outbox"])
            f.state["watch"] = {"terminal": True, "succeeded": False, "exit_code": 6, "quiescent": None}
            prompt = RESOURCE.wait(f.args, f.path, f.control, set(), lambda _: None,
                                   sleep=lambda _: self.fail("an observer failure returns at once"))
            state = JOIN.read_supervisor_phase_state(f.path, "att-parent")
            receipt = state.resource["outbox"]["receipt"]
            self.assertEqual((receipt["state"], receipt["reason"], receipt["exit_code"], receipt["run_id"]),
                             ("needs-attention", "observer-failed", 6, "watch"))
            self.assertEqual(receipt["successors"], [])
            self.assertFalse(receipt["verification_pass"] or receipt["workflow_complete"])
            self.assertTrue(JOIN.valid_resource_state(state.resource))
            self.assertIn("observer-failed", prompt)
            self.assertIn("adds no retry authorization", prompt)
            self.assertEqual(state.delivered_attempt_ids, frozenset())
            # The same pending receipt is returned again, never a second one.
            self.assertEqual(RESOURCE.wait(f.args, f.path, f.control, set(), lambda _: None), prompt)
            self.assertTrue(RESOURCE.acknowledge(f.path, "att-parent", state.resource["outbox"]["receipt_id"]))
            # Acknowledged once: the same failed observer does not wake the owner again.
            with self.assertRaises(Paused):
                RESOURCE.wait(f.args, f.path, f.control, set(), lambda _: None, sleep=pause)
            self.assertIsNone(JOIN.read_supervisor_phase_state(f.path, "att-parent").resource["outbox"])
        self.assertEqual(json.dumps(f.primary, sort_keys=True), primary_before)
        self.assertEqual(json.loads(f.registry.read_text())["runs"]["primary"]["status"], "running")

    def test_observer_failure_survives_the_primary_ending_before_acknowledgement(self):
        f = self._observer_fixture()
        RESOURCE = f.RESOURCE
        f.state["watch"] = {"terminal": True, "succeeded": False, "exit_code": 6, "quiescent": None}
        found_primary = {**f.primary}
        with mock.patch.object(RESOURCE, "context", return_value=f.ctx), \
             mock.patch.object(RESOURCE.RESUME, "supervisor_alive", return_value=True):
            prompt = RESOURCE.wait(f.args, f.path, f.control, set(), lambda _: None)
            # The primary's watch is gone: the receipt is still described from the observer row.
            f.ctx = (f.sup, {}, f.ledger, [])
            with mock.patch.object(RESOURCE, "current_responsibility", return_value={"ok": True}), \
                 mock.patch.object(RESOURCE, "resource_holder", return_value={
                     "origin": {"route_id": None, "route_hash": None, "route_file": None}}):
                f.sup.resource_predecessors = lambda *_: [({**f.armed, "route_id": None, "route_hash": None,
                    "route_file": None, "jobs": str(Path(f.args.jobs).resolve()),
                    "successor_external": True, "successor_command": None}, found_primary)]
                f.ctx = (f.sup, {}, f.ledger, [(f.armed, found_primary)])
                with mock.patch.object(RESOURCE, "context", return_value=f.ctx):
                    self.assertEqual(RESOURCE.pending_prompt(f.path, "att-parent", f.args, f.control), prompt)

    def test_observer_of_another_route_or_owner_is_not_this_owners_to_hear(self):
        for field, value in (("route", "/other"), ("node", "other-run"),
                             ("observer_of", "someone-else"), ("owner_wait", {"parent_attempt_id": "att-other"}),
                             ("pid", None), ("execution", {"kind": "compute-hosts"})):
            with self.subTest(field=field):
                f = self._observer_fixture({field: value})
                self.assertEqual(f.RESOURCE.observer_rows([(f.armed, f.primary)]), [])
        f = self._observer_fixture()
        self.assertEqual([row["run_id"] for _, row in f.RESOURCE.observer_rows([(f.armed, f.primary)])], ["watch"])

    def test_resource_state_reader_rejects_malformed_foreign_and_false_pass(self):
        import copy
        import dispatch_resource_wait as RESOURCE
        from types import SimpleNamespace
        path = self.root / "resource-state.json"
        JOIN.write_supervisor_state(path,"att-parent",set())
        resource = {"session_id":"same-native","delivered":[],"outbox":None}
        with JOIN._supervisor_state_lock(path):
            JOIN._write_supervisor_state_unlocked(path,"att-parent",set(),resource=resource)
        baseline = json.loads(path.read_text())
        for mutated in ([{}], [True], ["not-a-digest"], ["a"*64,"a"*64]):
            bad = copy.deepcopy(baseline)
            bad["resource"]["delivered"] = mutated
            path.write_text(json.dumps(bad))
            self.assertIsNone(JOIN.read_supervisor_phase_state(path,"att-parent"))
        path.write_text(json.dumps(baseline))
        JOIN.begin_supervisor_turn(path,"att-parent",set())
        self.assertEqual(JOIN.read_supervisor_phase_state(path,"att-parent").resource,resource)
        self.assertTrue(RESOURCE.needs_recovery(path,"att-parent",failed=True))
        self.assertFalse(RESOURCE.needs_recovery(path,"att-parent"))
        receipt = {"type":"resource-completion","parent_attempt_id":"att-parent","session_id":"same-native",
            "route_id":"rt-resource","route_hash":"sha256:route","jobs":str(self.jobs),"node":"full-run",
            "run_id":"approved","resource_key":"a"*64,"resource_sha256":"b"*64,"state":"succeeded",
            "exit_code":0,"reason":"STAGE_SUCCEEDED","verification_pass":False,"workflow_complete":False,
            "successors":["verify"]}
        resource["outbox"]={"receipt_id":"resource-"+RESOURCE.RESUME.row_digest(receipt)[:32],"digest":RESOURCE.RESUME.row_digest(receipt),
                            "key":"a"*64,"receipt":receipt}
        with JOIN._supervisor_state_lock(path):
            JOIN._write_supervisor_state_unlocked(path,"att-parent",set(),phase="deliverable",resource=resource)
        baseline = json.loads(path.read_text())
        for field,value in (("verification_pass",True),("workflow_complete",True),("exit_code",False),
                            ("state",[]),("parent_attempt_id","att-foreign"),("unrecognized","transport-ack")):
            bad = copy.deepcopy(baseline)
            box = bad["resource"]["outbox"]
            box["receipt"][field]=value
            box["digest"]=RESOURCE.RESUME.row_digest(box["receipt"])
            path.write_text(json.dumps(bad))
            self.assertIsNone(JOIN.read_supervisor_phase_state(path,"att-parent"))

        failed = {**receipt, "state": "needs-attention", "exit_code": None,
                  "reason": "FAILED_RETRYABLE", "successors": [],
                  "launch_error": {"type": "GPUUnavailable", "message": "Local GPU admission on controller: in use"}}
        def diagnostic_state(error, state="needs-attention"):
            message = {**failed, "state": state, "launch_error": error}
            digest = RESOURCE.RESUME.row_digest(message)
            return {"session_id": "same-native", "delivered": [], "outbox": {
                "receipt_id": "resource-" + digest[:32], "digest": digest, "key": "a" * 64, "receipt": message}}
        self.assertTrue(JOIN.valid_resource_state(diagnostic_state(failed["launch_error"])))
        for error in ({}, {"type": "GPUUnavailable", "message": "x", "extra": True},
                      {"type": "GPUUnavailable", "message": "x" * 2049},
                      {"type": "GPUUnavailable", "message": None}):
            self.assertFalse(JOIN.valid_resource_state(diagnostic_state(error)))
        self.assertFalse(JOIN.valid_resource_state(diagnostic_state(failed["launch_error"], state="cancelled")))

    def test_supervisor_phase_state_is_atomic_bounded_and_parent_scoped(self):
        state = self.root / "runtime" / "parent.json"
        JOIN.write_supervisor_state(state, "att-parent", {"att-b", "att-a"})
        self.assertEqual(
            JOIN.read_supervisor_state(state, "att-parent"),
            {"att-a", "att-b"},
        )
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(JOIN.read_supervisor_state(state, "att-foreign"))
        state.write_text('{"schema_version":1,"parent_attempt_id":"att-parent"}', encoding="utf-8")
        self.assertIsNone(JOIN.read_supervisor_state(state, "att-parent"))
        JOIN.remove_supervisor_state(state)
        self.assertFalse(state.exists())

    def test_supervisor_outbox_is_idempotent_and_detects_row_advance(self):
        state_path = self.root / "runtime" / "parent.json"
        child = JOIN.ChildRow(
            0,
            "open",
            "child",
            "att-a",
            row("open", "att-a", "att-parent", "child").rstrip("\n"),
            {
                "attempt_schema_version": "2",
                "attempt_id": "att-a",
                "parent_attempt_id": "att-parent",
            },
        )
        receipt = {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": "att-parent",
            "children": [
                {
                    "attempt_id": "att-a",
                    "status": "open",
                    "required_action": "complete-open",
                }
            ],
        }
        first = JOIN.prepare_supervisor_outbox(
            state_path, "att-parent", set(), receipt, [child]
        )
        second = JOIN.prepare_supervisor_outbox(
            state_path, "att-parent", set(), receipt, [child]
        )
        self.assertEqual(first.outbox, second.outbox)
        loaded = JOIN.read_supervisor_phase_state(state_path, "att-parent")
        self.assertEqual(loaded, first)
        self.assertEqual(JOIN.supervisor_outbox_row_state(first, [child]), "current")
        advanced = JOIN.ChildRow(
            child.order,
            "done",
            child.slug,
            child.attempt_id,
            child.raw.replace("\topen\t", "\tdone\t"),
            child.metadata,
        )
        self.assertEqual(
            JOIN.supervisor_outbox_row_state(first, [advanced]), "row-advanced"
        )
        self.assertTrue(
            JOIN.consume_supervisor_outbox_attempts(
                state_path, "att-parent", {"att-a"}
            )
        )
        consumed = JOIN.read_supervisor_phase_state(state_path, "att-parent")
        self.assertIsNotNone(consumed)
        self.assertIsNone(consumed.outbox)
        self.assertEqual(consumed.phase, "running-turn")
        self.assertFalse(
            JOIN.consume_supervisor_outbox_attempts(
                state_path, "att-parent", {"att-a"}
            )
        )
        transitions = [
            json.loads(line)
            for line in state_path.with_name(
                state_path.name + ".transitions.jsonl"
            ).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            [(event["previous_phase"], event["phase"]) for event in transitions],
            [("absent", "deliverable"), ("deliverable", "deliverable"),
             ("deliverable", "running-turn")],
        )
        self.assertTrue(all(event["outer_pid"] == os.getpid() for event in transitions))
        self.assertTrue(all(event["outer_pid_start"] for event in transitions))

    def test_runtime_acknowledges_exact_receipt_without_deciding_worker_outcome(self):
        path = self.root / "runtime" / "delivery.json"
        raw = row("open", "att-a", "att-parent", "child").rstrip("\n")
        child = JOIN.ChildRow(0, "open", "child", "att-a", raw,
                              {"attempt_id": "att-a", "parent_attempt_id": "att-parent"})
        receipt = {"schema_version": 2, "state": "ready", "parent_attempt_id": "att-parent",
                   "children": [{"attempt_id": "att-a", "status": "open",
                                 "required_action": "complete-open"}]}
        prepared = JOIN.prepare_supervisor_outbox(path, "att-parent", set(), receipt, [child])
        JOIN.begin_supervisor_turn(path, "att-parent", set(), receipt_id=prepared.outbox.receipt_id)
        receiving = JOIN.read_supervisor_phase_state(path, "att-parent")
        self.assertEqual(receiving.phase, "running-turn")
        self.assertEqual(receiving.outbox, prepared.outbox)
        # A restarted observer can still recover the pending receipt verbatim.
        self.assertEqual(receiving.delivered_attempt_ids, prepared.delivered_attempt_ids)
        before = path.read_bytes()
        self.assertFalse(JOIN.acknowledge_supervisor_delivery(path, "att-parent", "foreign"))
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(JOIN.acknowledge_supervisor_delivery(
            path, "att-parent", prepared.outbox.receipt_id))
        committed = path.read_bytes()
        self.assertTrue(JOIN.acknowledge_supervisor_delivery(
            path, "att-parent", prepared.outbox.receipt_id))
        self.assertEqual(path.read_bytes(), committed)
        state = JOIN.read_supervisor_phase_state(path, "att-parent")
        self.assertIsNone(state.outbox)
        self.assertEqual(state.delivered_attempt_ids, frozenset({"att-a"}))
        self.assertEqual(child.raw, raw)
        self.assertEqual(child.status, "open")
        # An old receiving turn cannot consume a new notification.
        replacement = JOIN.prepare_supervisor_outbox(path, "att-parent", {"att-a"},
            {**receipt, "children": [{"attempt_id": "att-b", "status": "open",
                                      "required_action": "complete-open"}]},
            [JOIN.ChildRow(1, "open", "b", "att-b", raw.replace("att-a", "att-b"),
                           {"attempt_id": "att-b", "parent_attempt_id": "att-parent"})])
        self.assertFalse(JOIN.acknowledge_supervisor_delivery(
            path, "att-parent", prepared.outbox.receipt_id))
        self.assertEqual(JOIN.read_supervisor_phase_state(path, "att-parent"), replacement)
        with self.assertRaisesRegex(JOIN.JoinContractError, "receipt-mismatch"):
            JOIN.begin_supervisor_turn(path, "att-parent", set(), receipt_id=prepared.outbox.receipt_id)
        self.assertEqual(JOIN.read_supervisor_phase_state(path, "att-parent"), replacement)

    def test_supervisor_outbox_partial_consume_preserves_same_receipt(self):
        state_path = self.root / "runtime" / "parent-batch.json"
        children = [
            JOIN.ChildRow(
                index,
                "done",
                f"child-{index}",
                attempt,
                row("done", attempt, "att-parent", f"child-{index}").rstrip("\n"),
                {
                    "attempt_schema_version": "2",
                    "attempt_id": attempt,
                    "parent_attempt_id": "att-parent",
                    "failure_class": "fail",
                },
            )
            for index, attempt in enumerate(("att-a", "att-b"))
        ]
        receipt = {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": "att-parent",
            "children": [
                {
                    "attempt_id": child.attempt_id,
                    "status": "done",
                    "required_action": "inspect-done-failure",
                }
                for child in children
            ],
        }
        prepared = JOIN.prepare_supervisor_outbox(
            state_path, "att-parent", set(), receipt, children
        )
        self.assertTrue(
            JOIN.consume_supervisor_outbox_attempts(
                state_path, "att-parent", {"att-a"}
            )
        )
        partial = JOIN.read_supervisor_phase_state(state_path, "att-parent")
        self.assertEqual(partial.outbox.receipt_id, prepared.outbox.receipt_id)
        self.assertEqual(partial.outbox.receipt_digest, prepared.outbox.receipt_digest)
        self.assertEqual(partial.outbox.receipt, receipt)
        self.assertEqual(partial.outbox.consumed_attempt_ids, frozenset({"att-a"}))
        JOIN.begin_supervisor_turn(state_path, "att-parent", set(),
                                   receipt_id=prepared.outbox.receipt_id)
        receiving = JOIN.read_supervisor_phase_state(state_path, "att-parent")
        self.assertEqual(receiving.phase, "running-turn")
        self.assertEqual(receiving.outbox, partial.outbox)
        self.assertFalse(
            JOIN.consume_supervisor_outbox_attempts(
                state_path, "att-parent", {"att-a"}
            )
        )
        self.assertTrue(
            JOIN.consume_supervisor_outbox_attempts(
                state_path, "att-parent", {"att-b"}
            )
        )

    def test_supervisor_outbox_refresh_preserves_identity_and_advances_action(self):
        state_path = self.root / "runtime" / "parent-refresh.json"
        child = JOIN.ChildRow(
            0,
            "open",
            "child",
            "att-a",
            row("open", "att-a", "att-parent", "child").rstrip("\n"),
            {
                "attempt_schema_version": "2",
                "attempt_id": "att-a",
                "parent_attempt_id": "att-parent",
            },
        )
        receipt = {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": "att-parent",
            "children": [{
                "attempt_id": "att-a",
                "status": "open",
                "required_action": "complete-open",
            }],
        }
        prepared = JOIN.prepare_supervisor_outbox(
            state_path, "att-parent", set(), receipt, [child]
        )
        advanced = JOIN.ChildRow(
            child.order,
            "done",
            child.slug,
            child.attempt_id,
            child.raw.replace("\topen\t", "\tdone\t") + ",failure_class=fail",
            {**child.metadata, "failure_class": "fail"},
        )
        self.jobs.write_text(advanced.raw + "\n", encoding="utf-8")
        refreshed = JOIN.refresh_supervisor_outbox_actions(
            state_path, "att-parent", [advanced], jobs=self.jobs
        )
        self.assertEqual(refreshed.outbox.receipt_id, prepared.outbox.receipt_id)
        self.assertNotEqual(
            refreshed.outbox.receipt_digest, prepared.outbox.receipt_digest
        )
        self.assertNotEqual(
            refreshed.outbox.row_revisions, prepared.outbox.row_revisions
        )
        child_receipt = refreshed.outbox.receipt["children"][0]
        self.assertEqual(child_receipt["status"], "done")
        self.assertEqual(
            child_receipt["required_action"], "inspect-done-failure"
        )
        self.assertEqual(child_receipt["reason"], "terminal-failure-or-unclosed")

    def test_delivery_timing_rejects_out_of_order_boundaries_and_stamps_once(self):
        timing = JOIN.delivery_timing_fields(last_child_terminal_ns=10)
        timing = JOIN.advance_delivery_timing(timing, "join_completed_ns", at_ns=20)
        timing = JOIN.advance_delivery_timing(timing, "same_thread_resume_ns", at_ns=30)
        self.assertEqual(
            JOIN.advance_delivery_timing(
                timing, "same_thread_resume_ns", at_ns=999
            )["same_thread_resume_ns"],
            30,
        )
        with self.assertRaisesRegex(JOIN.JoinContractError, "delivery-timing-order-invalid"):
            JOIN.advance_delivery_timing(timing, "exact_harvest_ns", at_ns=25)

    def test_session_children_select_only_stamped_exact_direct_rows(self):
        session = "thread-exact"
        depth_two = row("open", "att-depth-two", "att-parent", "depth-two")
        depth_two = depth_two.replace(
            "parent_attempt_id=att-parent", f"parent_sid={session}"
        )
        self.jobs.write_text(
            session_row("open", "att-native", session, "native")
            + session_row("open", "att-foreign", "thread-foreign", "foreign")
            + session_row("open", "att-legacy", session, "legacy", native=False)
            + depth_two,
            encoding="utf-8",
        )
        rows = JOIN.current_session_children(self.jobs, session)
        self.assertEqual([item.attempt_id for item in rows], ["att-native"])

    def test_session_batch_waits_for_every_exact_child(self):
        session = "thread-parent"
        self.jobs.write_text(
            session_row("open", "att-a", session, "a")
            + session_row("open", "att-b", session, "b")
            + session_row("open", "att-foreign", "thread-other", "foreign"),
            encoding="utf-8",
        )

        def close_batch() -> None:
            time.sleep(0.06)
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(session_row("done", "att-a", session, "a"))
            time.sleep(0.06)
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(session_row("done", "att-b", session, "b"))

        thread = threading.Thread(target=close_batch)
        thread.start()
        receipt = JOIN.join_session_batch(
            jobs=self.jobs,
            parent_session_id=session,
            interval=0.02,
            timeout=1,
            liveness_command=[str(self.live)],
        )
        thread.join(timeout=1)
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["parent_session_id"], session)
        self.assertEqual(
            {child["attempt_id"] for child in receipt["children"]},
            {"att-a", "att-b"},
        )

    def test_managed_session_batch_selects_exact_cross_harness_attempts(self):
        session = "thread-managed"
        managed = JOIN.MANAGED_SESSION_PARENT_DELIVERY
        self.jobs.write_text(
            session_row(
                "done", "att-codex", session, "codex-child",
                delivery=managed, harness="codex",
            )
            + session_row(
                "done", "att-claude", session, "claude-child",
                delivery=managed, harness="claude",
            )
            + session_row(
                "done", "att-legacy", session, "legacy-child",
                delivery=JOIN.SESSION_PARENT_DELIVERY,
            )
            + session_row(
                "done", "att-foreign", "thread-other", "foreign-child",
                delivery=managed,
            ),
            encoding="utf-8",
        )
        receipt = JOIN.join_session_batch(
            jobs=self.jobs,
            parent_session_id=session,
            expected_attempts={"att-codex", "att-claude"},
            parent_completion_delivery=managed,
            interval=0.02,
            timeout=1,
            liveness_command=[str(self.live)],
        )
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(
            {child["attempt_id"] for child in receipt["children"]},
            {"att-codex", "att-claude"},
        )
        self.assertNotIn("att-legacy", json.dumps(receipt))
        self.assertNotIn("att-foreign", json.dumps(receipt))

    def test_parent_session_state_is_atomic_bounded_and_hashed(self):
        session = "thread-private"
        state = JOIN.parent_session_state_path(self.jobs, session)
        self.assertNotIn(session, state.name)
        JOIN.register_parent_session_attempt(state, session, "att-a")
        JOIN.register_parent_session_attempt(state, session, "att-b")
        pending = JOIN.read_parent_session_batch_state(state, session)
        self.assertIsNotNone(pending)
        self.assertEqual(set(pending.attempt_ids), {"att-a", "att-b"})
        self.assertEqual(set(pending.delivered_attempt_ids), set())
        JOIN.write_parent_session_state(
            state,
            session,
            {"att-b", "att-a"},
            attempt_ids={"att-b", "att-a"},
        )
        self.assertEqual(
            JOIN.read_parent_session_state(state, session),
            {"att-a", "att-b"},
        )
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(JOIN.read_parent_session_state(state, "thread-foreign"))
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.consume_parent_session_attempt(
                state,
                session,
                "att-a",
                before_consume=lambda: False,
            )
        self.assertEqual(
            JOIN.read_parent_session_state(state, session),
            {"att-a", "att-b"},
        )
        self.assertTrue(JOIN.consume_parent_session_attempt(state, session, "att-a"))
        self.assertEqual(JOIN.read_parent_session_state(state, session), {"att-b"})
        self.assertTrue(JOIN.consume_parent_session_attempt(state, session, "att-b"))
        self.assertFalse(state.exists())

    def test_supervised_command_classifier_admits_only_exact_phase_actions(self):
        open_attempts = {"att-a", "att-b"}
        harvest = JOIN.classify_supervised_shell_command(
            base=JOIN.ROOT,
            command=(
                "adapters/codex/bin/preflight.sh harvest "
                "--attempt-id att-a --status open"
            ),
            open_attempt_ids=open_attempts,
            parent_slug="owner",
        )
        self.assertEqual(
            harvest,
            JOIN.SupervisorShellAction("harvest", "att-a", status="open"),
        )
        absolute_harvest = JOIN.classify_supervised_shell_command(
            base=JOIN.ROOT,
            command=(
                f"{JOIN.ROOT / 'adapters/codex/bin/preflight.sh'} harvest "
                "--attempt-id att-b --status open --mark-done"
            ),
            open_attempt_ids=open_attempts,
            parent_slug="owner",
        )
        self.assertEqual(
            absolute_harvest,
            JOIN.SupervisorShellAction(
                "harvest", "att-b", status="open", mark_done=True
            ),
        )
        harvest_all = JOIN.classify_supervised_shell_command(
            base=JOIN.ROOT,
            command=(
                "adapters/codex/bin/preflight.sh harvest "
                "--attempt-id att-a --status all"
            ),
            open_attempt_ids=open_attempts,
            parent_slug="owner",
        )
        self.assertEqual(
            harvest_all,
            JOIN.SupervisorShellAction("harvest", "att-a", status="all"),
        )
        dispatch = JOIN.classify_supervised_shell_command(
            base=JOIN.ROOT,
            command=(
                "python3 utilities/dispatch-node.py --route /tmp/route.json "
                "--node implement --adapter claude --action start --slug worker-b "
                "--parent owner -- --jobs /tmp/jobs.log"
            ),
            open_attempt_ids=open_attempts,
            parent_slug="owner",
        )
        self.assertEqual(dispatch, JOIN.SupervisorShellAction("dispatch"))
        batch = JOIN.classify_supervised_shell_command(
            base=JOIN.ROOT,
            command=(
                "adapters/codex/bin/preflight.sh dispatch-batch "
                "--route /tmp/route.json --replica-group plan "
                "--action start --slug-prefix review --parent owner "
                "--jobs /tmp/jobs.log"
            ),
            open_attempt_ids=open_attempts,
            parent_slug="owner",
        )
        self.assertEqual(batch, JOIN.SupervisorShellAction("dispatch-batch"))
        for command in (
            "adapters/codex/bin/preflight.sh harvest --attempt-id att-c --status open",
            "adapters/codex/bin/preflight.sh harvest --attempt-id att-a --status open; git status",
            (
                "utilities/dispatch-node.py --route /tmp/route.json --node implement "
                "--adapter codex --action start --slug worker-b --parent foreign"
            ),
            (
                "/tmp/python3 utilities/dispatch-node.py --route /tmp/route.json "
                "--node implement --adapter codex --action start --slug worker-b "
                "--parent owner"
            ),
            "git status --short",
            (
                "adapters/codex/bin/preflight.sh dispatch-batch "
                "--route /tmp/route.json --replica-group plan --action start "
                "--slug-prefix review --parent foreign"
            ),
            (
                "adapters/codex/bin/preflight.sh dispatch-batch "
                "--route /tmp/route.json --replica-group plan --action start "
                "--slug-prefix review --parent owner --jobs /tmp/a.log "
                "--jobs /tmp/b.log"
            ),
        ):
            with self.subTest(command=command):
                self.assertIsNone(
                    JOIN.classify_supervised_shell_command(
                        base=JOIN.ROOT,
                        command=command,
                        open_attempt_ids=open_attempts,
                        parent_slug="owner",
                    )
                )

    def test_supervised_env_alone_turns_on_the_strict_owner_binding(self):
        # Production behaviour the hermeticity block above exists for: the live
        # session's completion mode is a real input, so any suite that lets it
        # leak in measures its host instead of the code.
        self.assertFalse(
            JOIN._strict_supervisor_binding_requested(
                jobs=None, parent_attempt_id="", route_file=None, route_id=""
            )
        )
        with mock.patch.dict(
            JOIN.os.environ, {"AGENT_DISPATCH_COMPLETION_MODE": "supervised"}
        ):
            self.assertTrue(
                JOIN._strict_supervisor_binding_requested(
                    jobs=None, parent_attempt_id="", route_file=None, route_id=""
                )
            )
            self.assertIsNone(
                JOIN.classify_supervised_shell_command(
                    base=JOIN.ROOT,
                    command=(
                        "python3 utilities/dispatch-node.py "
                        "--route /tmp/route.json --node implement "
                        "--adapter claude --action start --slug worker-b "
                        "--parent owner -- --jobs /tmp/jobs.log"
                    ),
                    open_attempt_ids={"att-a"},
                    parent_slug="owner",
                )
            )

    def test_strict_supervisor_admits_only_one_missing_leg_of_three_way_group(self):
        parent = "att-parent"
        route_id = "route-n3"
        group = "frame"
        route_file = self.root / "route.json"
        route_file.write_text(
            json.dumps(
                {
                    "route_id": route_id,
                    "nodes": [
                        {
                            "id": node,
                            "dispatch_depth": 2,
                            "parallel_group": group,
                            "replica_group": group,
                        }
                        for node in ("frame-a", "frame-b", "frame-c")
                    ],
                }
            ),
            encoding="utf-8",
        )

        def command() -> str:
            return (
                "adapters/codex/bin/preflight.sh dispatch-batch "
                f"--route {route_file} --parallel-group {group} --action start "
                f"--slug-prefix frame --parent owner --jobs {self.jobs}"
            )

        rows = [
            parallel_row(
                attempt=f"att-{suffix}",
                parent=parent,
                node=f"frame-{suffix}",
                group=group,
                declared_size=3,
                route_id=route_id,
                route_file=route_file,
            )
            for suffix in ("a", "b", "c")
        ]

        self.jobs.write_text(rows[0], encoding="utf-8")
        self.assertIsNone(
            JOIN.classify_supervised_shell_command(
                base=JOIN.ROOT,
                command=command(),
                open_attempt_ids={"att-a"},
                parent_slug="owner",
                jobs=self.jobs,
                parent_attempt_id=parent,
                route_file=route_file,
                route_id=route_id,
            )
        )

        self.jobs.write_text("".join(rows[:2]), encoding="utf-8")
        self.assertEqual(
            JOIN.classify_supervised_shell_command(
                base=JOIN.ROOT,
                command=command(),
                open_attempt_ids={"att-a", "att-b"},
                parent_slug="owner",
                jobs=self.jobs,
                parent_attempt_id=parent,
                route_file=route_file,
                route_id=route_id,
            ),
            JOIN.SupervisorShellAction("dispatch-batch"),
        )

        self.jobs.write_text("".join(rows), encoding="utf-8")
        self.assertIsNone(
            JOIN.classify_supervised_shell_command(
                base=JOIN.ROOT,
                command=command(),
                open_attempt_ids={"att-a", "att-b", "att-c"},
                parent_slug="owner",
                jobs=self.jobs,
                parent_attempt_id=parent,
                route_file=route_file,
                route_id=route_id,
            )
        )

    def test_strict_supervisor_rejects_direct_dispatch_of_parallel_leg(self):
        parent = "att-parent"
        route_id = "route-n2"
        group = "plan"
        route_file = self.root / "route.json"
        route_file.write_text(
            json.dumps(
                {
                    "route_id": route_id,
                    "nodes": [
                        {
                            "id": node,
                            "dispatch_depth": 2,
                            "parallel_group": group,
                            "replica_group": group,
                        }
                        for node in ("plan-a", "plan-b")
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.jobs.write_text(
            parallel_row(
                attempt="att-a",
                parent=parent,
                node="plan-a",
                group=group,
                declared_size=2,
                route_id=route_id,
                route_file=route_file,
            ),
            encoding="utf-8",
        )
        command = (
            f"python3 utilities/dispatch-node.py --route {route_file} "
            "--node plan-b --adapter claude --action start --slug plan-b "
            f"--parent owner -- --jobs {self.jobs}"
        )
        self.assertIsNone(
            JOIN.classify_supervised_shell_command(
                base=JOIN.ROOT,
                command=command,
                open_attempt_ids={"att-a"},
                parent_slug="owner",
                jobs=self.jobs,
                parent_attempt_id=parent,
                route_file=route_file,
                route_id=route_id,
            )
        )


def sealed_cancellation_metadata() -> dict[str, str]:
    # A dead-but-locally-scannable identity: this is the wedge's real shape --
    # a supervisor/operator observer that CAN see the process is gone (same
    # namespace, pid genuinely absent) but was blocked from trusting that
    # local read without a durable receipt. pid_observer_ns matches this
    # process's own namespace so authoritative_process_identities finds a
    # local candidate; pid=99999996 is a pid that does not exist.
    observer = os.readlink("/proc/self/ns/pid")
    return {
        "pid_scope": "namespace-local",
        "pid": "99999996", "pid_start": D.process_start_ticks(os.getpid()), "pgid": "99999996",
        "pid_observer_ns": observer, "pid_ns": observer,
        "cancellation_quiescence_receipt": D.ATTEMPT_CANCELLATION_QUIESCENCE_RECEIPT,
        "cancellation_receipt_digest": "sha256:" + "c" * 64,
        "quiescence_pgid_proof": D.GROUP_REAP_PROOF,
        "quiescence_descendant_proof": D.ATTEMPT_DESCENDANT_PROOF,
    }


def sealed_cancellation_metadata_without_receipt() -> dict[str, str]:
    observer = os.readlink("/proc/self/ns/pid")
    return {
        "pid_scope": "namespace-local",
        "pid": "99999996", "pid_start": D.process_start_ticks(os.getpid()), "pgid": "99999996",
        "pid_observer_ns": observer, "pid_ns": observer,
    }


def load_supervisor(name: str):
    spec = importlib.util.spec_from_file_location(
        f"harvest_parity_{name}", HERE / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class NormalReadyCleanupJoinTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs.log"
        namespace = D.process_namespace_identity()
        self.meta = {
            "harness": "codex", "worker_type": "stage",
            "fallback_hop": "same-harness-headless",
            "pid": "99999996", "pgid": "99999996", "pid_start": "123",
            "pid_ns": namespace, "pid_observer_ns": namespace,
            "launch_lifecycle": "foreground-scoped",
            "launch_outcome": "governed-process-reaped",
            "group_reap_proof": D.GROUP_REAP_PROOF, "group_reap_pgid": "99999996",
            "failure_class": "fail", "completion_marker": "original-marker",
            "delivery_receipt_b64": "original-delivery",
        }
        self.empty = D.ProcessGroupObservation("empty")
        self.denied = D.ProcessGroupObservation(
            "unverifiable", reason="procfs-environ:997325:same-uid-unobservable")

    def write_row(self, **extra):
        self.jobs.write_text(row("done", "att-ready", "att-parent", "ready",
            "completed-review-blocking", process_metadata={**self.meta, **extra}))

    def observations(self, tag=None):
        stack = contextlib.ExitStack()
        stack.enter_context(patch_split(D, "_proc_observation", return_value=("missing", "", "")))
        stack.enter_context(patch_split(D, "process_group_observation", return_value=self.empty))
        stack.enter_context(patch_split(D, "attempt_tagged_descendants", return_value=tag or self.empty))
        stack.enter_context(patch_split(D, "attempt_scan_namespace_authority", return_value=True))
        stack.enter_context(patch_split(D, "observer_namespace_extinct", return_value="present"))
        return stack

    def join(self, recover=True):
        return JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                               timeout=0, recover_receiptless=recover)

    def test_normal_ready_join_seals_once_and_common_consumers_keep_judgment(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness), self.observations():
                self.write_row(harness=harness)
                self.jobs.write_text(self.jobs.read_text().replace("\tdone\t", "\topen\t", 1))
                original = JOIN.current_attempt_row(self.jobs, "att-ready")
                self.assertTrue(D.close_attempt_row(self.jobs, "att-ready", "completed-review-blocking"))
                marker = self.root / "marker.json"
                history = self.root / "history.jsonl"
                marker.write_bytes(b'original marker\n')
                history.write_bytes(b'original history\n')
                with mock.patch.object(JOIN, "inspect_terminal_attempt") as judge, \
                     mock.patch.object(JOIN, "recover_receiptless_attempt") as recover:
                    self.assertEqual(self.join()["state"], "ready")
                    saved = JOIN.current_attempt_row(self.jobs, "att-ready")
                    self.assertIn("cleanup_receipt_digest", saved.metadata)
                    record = json.loads(base64.b64decode(saved.metadata["cleanup_receipt_b64"]))
                    self.assertEqual(record["receipt_type"], "attempt-cleanup-v1")
                    self.assertEqual(record["proof_source"], "exact-teardown")
                    self.assertTrue(record["namespace_authority"])
                    self.assertEqual(saved.status, "done")
                    self.assertEqual({k: saved.metadata[k] for k in original.metadata}, original.metadata)
                    sealed = self.jobs.read_bytes()
                    self.assertEqual(self.join()["state"], "ready")
                    self.assertEqual(self.jobs.read_bytes(), sealed)
                judge.assert_not_called()
                recover.assert_not_called()
                self.assertEqual(marker.read_bytes(), b'original marker\n')
                self.assertEqual(history.read_bytes(), b'original history\n')
                with self.observations(tag=self.denied):
                    self.assertEqual(self.join()["state"], "ready")
                    self.assertEqual(self.jobs.read_bytes(), sealed)
                    without = {k: v for k, v in saved.metadata.items()
                               if not k.startswith("cleanup_receipt_")}
                    self.assertEqual(D.attempt_process_quiescence(
                        without, terminal_receipt=True).state, "unverifiable")

    def test_default_ready_join_never_calls_cleanup_producer(self):
        self.write_row()
        original = self.jobs.read_bytes()
        with self.observations(), mock.patch.object(JOIN, "resolve_attempt_cleanup") as producer:
            self.assertEqual(self.join(recover=False)["state"], "ready")
        producer.assert_not_called()
        self.assertEqual(self.jobs.read_bytes(), original)

    def test_unproved_cleanup_adds_no_terminal_gate(self):
        self.write_row()
        self.jobs.write_text(self.jobs.read_text().replace("\tdone\t", "\topen\t", 1))
        with self.observations(tag=self.denied):
            self.assertTrue(D.close_attempt_row(self.jobs, "att-ready", "completed-review-blocking"))
        saved = JOIN.current_attempt_row(self.jobs, "att-ready")
        self.assertEqual(saved.status, "done")
        self.assertEqual(saved.metadata['failure_class'], 'fail')
        self.assertNotIn('cleanup_receipt_digest', saved.metadata)

    def test_recovery_ready_join_keeps_previously_published_bytes(self):
        self.write_row()
        original = self.jobs.read_bytes()
        with self.observations(), mock.patch.object(JOIN, "resolve_attempt_cleanup") as producer:
            self.assertEqual(self.join()["state"], "ready")
        producer.assert_not_called()
        self.assertEqual(self.jobs.read_bytes(), original)

    def test_changed_binding_is_not_overwritten_and_join_refreshes(self):
        self.write_row()
        annotate = D.annotate_attempt_row_if
        def race(jobs, attempt, values, predicate, **kwargs):
            self.jobs.write_text(self.jobs.read_text().replace("pid_start=123", "pid_start=456"))
            return annotate(jobs, attempt, values, predicate, **kwargs)
        with self.observations(), patch_split(D, "annotate_attempt_row_if", side_effect=race):
            outcome = D.resolve_attempt_cleanup(self.jobs, "att-ready", apply=True)
            self.assertFalse(outcome["changed"])
            result = self.join()
        self.assertEqual(result["state"], "ready")
        saved = JOIN.current_attempt_row(self.jobs, "att-ready")
        self.assertEqual(saved.metadata["pid_start"], "456")
        self.assertNotIn("cleanup_receipt_digest", saved.metadata)

    def test_live_observation_after_receipt_commit_keeps_join_pending(self):
        self.write_row()
        self.jobs.write_text(self.jobs.read_text().replace("\tdone\t", "\topen\t", 1))
        producer = D._terminal_cleanup_values
        live = D.ProcessGroupObservation("populated", ((42, "901", "S"),))
        with self.observations() as stack:
            tags = stack.enter_context(patch_split(D, "attempt_tagged_descendants", return_value=self.empty))
            def commit(*args, **kwargs):
                outcome = producer(*args, **kwargs)
                self.assertIn("cleanup_receipt_digest", outcome)
                tags.return_value = live
                return outcome
            with patch_split(D, "_terminal_cleanup_values", side_effect=commit):
                self.assertTrue(D.close_attempt_row(self.jobs, "att-ready", "completed-review-blocking"))
                result = self.join()
        self.assertEqual(result["state"], "timeout", result)
        self.assertEqual(result["children"][0]["readiness"], "pending")


class HarvestVocabularyTest(unittest.TestCase):
    """DC-3, DC-4 (plan SS5.7 / SS3.4 D1, D1b): one harvest vocabulary."""

    HARVEST = f"python3 {JOIN.ROOT / 'utilities/dispatch-harvest.py'}"
    CODEX_WRAPPER = f"{JOIN.ROOT / 'adapters/codex/bin/preflight.sh'} harvest"

    def setUp(self):
        self.claude = load_supervisor("claude-session-supervisor")
        self.codex = load_supervisor("codex-app-server-supervisor")
        self.jobs = "/fixture/jobs.log"
        self.base = {"attempt_id": "att-a"}
        self.open_ids = {"att-a"}

    def _classify(self, line: str):
        # base is the worker cwd in production (registered-parent-park.py
        # derives it the same way); codex's completion_prompt emits a
        # ROOT-relative path, so base must actually be ROOT for the relative
        # form to resolve to the real contract path.
        return JOIN.classify_supervised_shell_command(
            base=JOIN.ROOT,
            command=line,
            open_attempt_ids=self.open_ids,
            parent_slug="fixture-slug",
            jobs=Path(self.jobs),
        )

    def test_command_projection_preserves_exact_arguments_without_prose_punctuation(self):
        jobs = "/fixture root/owner's exact jobs.log"
        command = JOIN.completion_harvest_command("att-exact", "complete-open", jobs=jobs)
        tokens = shlex.split(command)
        self.assertEqual(tokens[0], "python3")
        self.assertTrue(tokens[1].endswith("/utilities/dispatch-harvest.py"))
        self.assertTrue(Path(tokens[1]).is_file())
        self.assertNotIn("/adapters/", command)
        self.assertEqual(tokens[2:], ["--jobs", jobs, "--attempt-id", "att-exact",
                                      "--status", "open", "--mark-done"])
        command = JOIN.completion_harvest_command("att-exact", "inspect-done-failure", jobs=jobs)
        tokens = shlex.split(command)
        self.assertEqual(tokens[0], "python3")
        self.assertTrue(tokens[1].endswith("/utilities/dispatch-registry.py"))
        self.assertEqual(tokens[2:], ["observed-status", "--jobs", jobs, "--attempt", "att-exact"])
        self.assertEqual(JOIN.completion_harvest_command("att-exact", "advance-completed", jobs=jobs), "")

    def test_incident_command_with_jobs_now_classifies(self):
        # D-1: the exact command string the incident denied.
        line = (
            f"{self.HARVEST} --jobs {self.jobs} "
            "--attempt-id att-a --status done --failure-detail"
        )
        action = self._classify(line)
        self.assertIsNotNone(action)
        self.assertEqual(action.kind, "harvest")
        self.assertEqual(action.attempt_id, "att-a")
        self.assertEqual(action.status, "done")
        self.assertTrue(action.failure_detail)

    def test_open_status_with_jobs_and_mark_done_classifies(self):
        # D-2
        line = (
            f"{self.HARVEST} --jobs {self.jobs} "
            "--attempt-id att-a --status open --mark-done"
        )
        action = self._classify(line)
        self.assertIsNotNone(action)
        self.assertTrue(action.mark_done)

    def test_jobs_supplied_twice_or_valueless_is_rejected(self):
        # D-3: the value-option arity check still rejects malformed --jobs.
        twice = (
            f"{self.HARVEST} --jobs {self.jobs} "
            f"--jobs {self.jobs} --attempt-id att-a --status open --mark-done"
        )
        self.assertIsNone(self._classify(twice))
        valueless = (
            f"{self.HARVEST} --jobs "
            "--attempt-id att-a --status open --mark-done"
        )
        self.assertIsNone(self._classify(valueless))

    def test_codex_wrapper_line_from_an_earlier_receipt_still_classifies(self):
        line = f"{self.CODEX_WRAPPER} --jobs {self.jobs} --attempt-id att-a --status open --mark-done"
        action = self._classify(line)
        self.assertIsNotNone(action)
        self.assertTrue(action.mark_done)
        self.assertEqual(JOIN.harvest_command_lines(line), [line])

    def test_previous_wording_names_the_codex_wrapper_of_the_same_tree(self):
        current = JOIN.completion_harvest_command("att-a", "complete-open", jobs=self.jobs)
        text = "Completion bookkeeping for the listed attempts:\n" + current + "\ntail"
        previous = JOIN.previous_harvest_wording(text)
        self.assertEqual(previous, "Completion bookkeeping for the listed attempts:\n"
                         f"{self.CODEX_WRAPPER} --jobs {self.jobs} --attempt-id att-a "
                         "--status open --mark-done\ntail")
        inspect = JOIN.completion_harvest_command("att-a", "inspect-done-failure", jobs=self.jobs)
        self.assertEqual(JOIN.previous_harvest_wording(inspect), inspect)

    def test_every_owner_harness_is_shown_the_same_shared_line(self):
        receipt = {"children": [{"attempt_id": "att-a", "required_action": "complete-open"}]}
        lines = {name: JOIN.harvest_command_lines(module.completion_prompt(receipt, jobs=self.jobs))
                 for name, module in (("claude-session", self.claude), ("codex-app-server", self.codex))}
        self.assertEqual(lines["claude-session"], lines["codex-app-server"])
        self.assertEqual(len(lines["claude-session"]), 1)
        self.assertTrue(lines["claude-session"][0].startswith(self.HARVEST + " "))

    def test_jobs_pointed_at_another_registry_is_rejected(self):
        line = (
            f"{self.HARVEST} --jobs /other/jobs.log "
            "--attempt-id att-a --status open --mark-done"
        )
        self.assertIsNone(self._classify(line))

    def test_precheck_on_satisfiable_receipt_is_the_only_in_tree_outcome(self):
        # D-6a: with D1 applied, the precheck must never itself find an
        # unsatisfiable line for any producer/required_action combination.
        for required_action in ("complete-open", "inspect-done-failure", "advance-completed"):
            receipt = {"children": [{"attempt_id": "att-a", "required_action": required_action}]}
            for prompt in (
                self.claude.completion_prompt(receipt, jobs=self.jobs),
                self.codex.completion_prompt(receipt, jobs=self.jobs),
            ):
                lines = JOIN.harvest_command_lines(prompt)
                self.assertNotIn("--failure-detail", prompt)
                self.assertNotIn("Run only", prompt)
                self.assertIn("This receipt creates no new approval step", prompt)
                satisfiable, reason = JOIN.supervisor_receipt_satisfiable(
                    lines,
                    base=JOIN.ROOT,
                    open_attempt_ids=self.open_ids,
                    parent_slug="fixture-slug",
                    jobs=Path(self.jobs),
                )
                self.assertTrue(satisfiable, (required_action, lines, reason))

    def test_guarded_attempt_ids_is_the_hooks_own_derivation(self):
        # D-6a (extension): the precheck's guarded set is the park hook's set.
        # open|running, plus non-quiescent rows, plus the outbox's unconsumed
        # attempts -- one function, so a supervisor cannot answer satisfiable
        # for a command the guard then denies.
        rows = [
            # `done` with no terminal evidence is still non-quiescent, so it
            # stays guarded: process liveness alone cannot release the guard at
            # the closure boundary.
            JOIN.ChildRow(0, "done", "child-a", "att-a", "", {}),
            JOIN.ChildRow(1, "open", "child-b", "att-b", "", {}),
        ]
        self.assertEqual(
            JOIN.supervisor_guarded_attempt_ids(rows, None), {"att-a", "att-b"}
        )
        outbox = JOIN.SupervisorOutbox(
            "receipt-1", "digest-1", frozenset({"att-c", "att-d"}), (),
            None, frozenset({"att-d"}),
        )
        # att-c is an unconsumed outbox attempt and joins the set; att-d was
        # consumed and does not.
        self.assertEqual(
            JOIN.supervisor_guarded_attempt_ids(rows, outbox),
            {"att-a", "att-b", "att-c"},
        )

    def test_producer_guard_parity_no_hand_written_literals(self):
        # D-4: the durable guard against vocabulary drift. Every line either
        # producer can emit, for every required_action value, must classify.
        receipts = [
            {"children": [{"attempt_id": "att-a", "required_action": action}]}
            for action in ("complete-open", "inspect-done-failure", "advance-completed")
        ]
        prompts = []
        for receipt in receipts:
            prompts.append(self.claude.completion_prompt(receipt, jobs=self.jobs))
            prompts.append(self.codex.completion_prompt(receipt, jobs=self.jobs))
        checked_any = False
        for prompt in prompts:
            for line in JOIN.harvest_command_lines(prompt):
                checked_any = True
                self.assertIsNotNone(
                    self._classify(line), f"guard rejected producer line: {line!r}"
                )
        self.assertTrue(checked_any, "no harvest lines were generated to check")


class OwnerReleaseJoinTest(unittest.TestCase):
    """J-1..J-3, J-6, J-7 (plan SS5.4): the cancellation receipt clears the wedge."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs.log"

    def test_open_namespace_local_row_with_no_receipt_stays_pending(self):
        # J-1 (regression: the wedge as it exists today). Same locally-dead
        # identity as J-2/J-3 but with no cancellation receipt and a status
        # that forces the terminal-receipt gate (done), so this is the exact
        # wedge the guard clause exists to leave closed absent a receipt.
        self.jobs.write_text(
            row("done", "att-j1", "att-parent", "j1",
                process_metadata=sealed_cancellation_metadata_without_receipt()),
            encoding="utf-8",
        )
        self.assertIn(
            "att-j1",
            JOIN.pending_attempt_ids(JOIN.current_children(self.jobs, "att-parent")),
        )

    def test_automatic_seal_and_close_clears_readiness(self):
        # J-2
        self.jobs.write_text(
            row("done", "att-j2", "att-parent", "j2",
                process_metadata={
                    **sealed_cancellation_metadata(),
                    "failure_class": "cancelled",
                    "note": "cancelled-receipt-unavailable",
                }),
            encoding="utf-8",
        )
        self.assertNotIn(
            "att-j2",
            JOIN.pending_attempt_ids(JOIN.current_children(self.jobs, "att-parent")),
        )

    def test_manually_cancelled_and_sealed_row_clears_readiness(self):
        # J-3 (closes incident item 4)
        self.jobs.write_text(
            row("done", "att-j3", "att-parent", "j3",
                process_metadata={
                    **sealed_cancellation_metadata(),
                    "failure_class": "cancelled",
                    "note": "cancelled-receipt-unavailable",
                    "classifier_source": "operator-receiptless-cancel-v1",
                }),
            encoding="utf-8",
        )
        self.assertNotIn(
            "att-j3",
            JOIN.pending_attempt_ids(JOIN.current_children(self.jobs, "att-parent")),
        )

    def test_sd79_negative_cancelled_row_is_not_a_general_successor_pass(self):
        # J-6 (SD-79 negative, end-to-end)
        self.jobs.write_text(
            row("done", "att-j6", "att-parent", "j6",
                process_metadata={
                    **sealed_cancellation_metadata(),
                    "failure_class": "cancelled",
                    "note": "cancelled-receipt-unavailable",
                }),
            encoding="utf-8",
        )
        rows = JOIN.current_children(self.jobs, "att-parent")
        self.assertNotIn("att-j6", JOIN.pending_attempt_ids(rows))
        meta = rows[0].metadata
        self.assertEqual(D.post_exit_receipt_reason(meta), "")
        self.assertEqual(D.cancellation_receipt_reason(meta), "cancellation-receipt-sealed")

    def test_genuine_detached_drain_receipt_stays_ready(self):
        # J-7 (regression: the healthy path -- a real portable post-exit
        # receipt, not the new cancellation receipt)
        self.jobs.write_text(
            row("done", "att-j7", "att-parent", "j7",
                process_metadata={
                    "pid_scope": "namespace-local",
                    "pid": "41", "pid_start": "900", "pgid": "41",
                    "pid_observer_ns": "pid:[401]", "pid_ns": "pid:[401]",
                    "launch_lifecycle": "detached",
                    "launch_outcome": "governed-process-group-drained",
                    "group_reap_proof": D.GROUP_REAP_PROOF,
                    "group_reap_pgid": "41",
                    "attempt_descendant_proof": D.ATTEMPT_DESCENDANT_PROOF,
                    "attempt_descendant_observer_ns": "pid:[401]",
                }),
            encoding="utf-8",
        )
        self.assertNotIn(
            "att-j7",
            JOIN.pending_attempt_ids(JOIN.current_children(self.jobs, "att-parent")),
        )


class FinishedChildClosure(unittest.TestCase):
    """The supervised owner has no legal way to close a route-bound child.

    `dispatch-harvest --mark-done` refuses a route-bound node with
    `route-completion-required`, and the park hook admits only that harvest
    command — so the supervisor must close it from evidence itself or the batch
    deadlocks (observed 5x on 2026-07-28).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        # artifact-root.sh resolves the canonical root from the worktree, so the
        # fixture must present a real one rather than an arbitrary directory.
        self.artifact = self.base / ".agent_reports"
        self.artifact.mkdir()
        self.environment = mock.patch.dict(
            os.environ,
            {
                "AGENT_ARTIFACT_ROOT": str(self.artifact),
                "AGENT_MODEL_GOVERNOR_ROOT": str(
                    self.artifact / ".runtime" / "model-worker-governor"
                ),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.jobs = self.base / "jobs.log"
        self.jobs.touch()

    def child(self, *, route: bool = True, verdict: str = "PASS",
              artifact: str | None = "brief.md", quiescent: bool = False,
              attempt_id: str = "att-child",
              subsession: bool = False) -> JOIN.ChildRow:
        log = self.base / f"{attempt_id}.claude.jsonl"
        target = "-" if artifact is None else str(self.artifact / artifact)
        if artifact is not None:
            (self.artifact / artifact).write_text("evidence\n", encoding="utf-8")
        log.write_text(
            json.dumps({"type": "system", "subtype": "init"}) + "\n"
            + json.dumps({
                "type": "result", "subtype": "success", "is_error": False,
                "result": f"artifact: {target}\nverdict: {verdict}\nblocker: none",
            }) + "\n",
            encoding="utf-8",
        )
        meta = {
            "attempt_id": attempt_id, "attempt_schema_version": "2", "dispatch_depth": "2",
            "transport": "headless", "execution_surface": "registered-headless",
            "registered_worker": "1", "fallback_hop": "same-harness-headless",
            "harness": "claude", "log_file": str(log),
            "artifact_root": str(self.artifact),
        }
        if quiescent:
            # No PID recorded and an atomic-launch outcome that proves no
            # governed process remains -> attempt_process_quiescence()
            # classifies this as quiescent without needing a real PID probe.
            meta["launch_outcome"] = "reaped-before-publish"
        if route:
            meta["route_file"] = str(self.base / "route.json")
            meta["route_node"] = "frame"
        if subsession:
            # SD-96 slice: no supervisor (one-shot delivery), no stage gate
            # authority. Exactly the shape of the observed row att-174d9f66.
            meta["subsession_id"] = "ss-fixture"
            meta["stage_authority"] = "0"
            meta["session_chain_id"] = "ssc-fixture"
            meta["subsession_index"] = "1"
            meta["subsession_count"] = "5"
            meta["subsession_mode"] = "serial"
            meta["subsession_purpose"] = "planned"
            meta["completion_delivery"] = "one-shot"
            # SD-96 requires the full slice contract on the row before it can be
            # closed (`subsession-metadata-missing`); a real slice carries these,
            # so the fixture must too.
            meta["route_id"] = "rt-fixture"
            meta["phase_brief"] = str(self.base / "phase-brief.md")
            meta["phase_brief_sha256"] = "a" * 64
            meta["state_ledger"] = str(self.base / "state-ledger.json")
            meta["fixed_files_sha256"] = "b" * 64
            meta["narrow_verify_sha256"] = "c" * 64
            meta["expected_round_trips"] = "1"
        raw = "\t".join([
            "2026-07-28T06:00:00.000000Z", "open", str(self.base), str(self.base),
            f"{attempt_id}-slug", ",".join(f"{k}={v}" for k, v in meta.items()),
        ])
        return JOIN.ChildRow(
            order=0, status="open", slug=f"{attempt_id}-slug", attempt_id=attempt_id,
            raw=raw, metadata=meta,
        )

    def test_fail_review_with_drained_residue_is_joined_without_completion_marker(self):
        child = self.child(verdict="FAIL", artifact="round_1.md")
        namespace = D.process_namespace_identity()
        metadata = dict(child.metadata, parent_attempt_id="att-parent", worker_type="review",
                        launch_lifecycle="detached", launch_outcome="governed-process-group-drained",
                        pid="99999996", pid_start=D.process_start_ticks(os.getpid()), pgid="99999996",
                        pid_scope="namespace-local", pid_observer_ns=namespace, pid_ns=namespace,
                        group_reap_proof=D.GROUP_REAP_PROOF, group_reap_pgid="99999996",
                        attempt_descendant_proof=D.ATTEMPT_DESCENDANT_RESIDUE_PROOF,
                        attempt_descendant_residue="99999997:2",
                        attempt_descendant_residue_count="1",
                        attempt_descendant_residue_basis="terminal-envelope",
                        attempt_descendant_residue_at="2026-10-03T00:00:00Z",
                        attempt_descendant_observer_ns=namespace)
        fields = child.raw.split("\t")
        fields[5] = ",".join(f"{key}={value}" for key, value in metadata.items())
        self.jobs.write_text("\t".join(fields) + "\n", encoding="utf-8")

        def drain(_jobs, attempt):
            attempt_id = attempt.attempt_id
            self.assertEqual(attempt_id, child.attempt_id)
            current = JOIN.current_attempt_row(self.jobs, attempt_id)
            updated = dict(current.metadata, attempt_descendant_proof=D.ATTEMPT_DESCENDANT_PROOF)
            for key in ("attempt_descendant_residue", "attempt_descendant_residue_count",
                        "attempt_descendant_residue_basis", "attempt_descendant_residue_at"):
                updated.pop(key, None)
            row_fields = current.raw.rstrip("\n").split("\t")
            row_fields[5] = ",".join(f"{key}={value}" for key, value in updated.items())
            self.jobs.write_text("\t".join(row_fields) + "\n", encoding="utf-8")
            return {"attempt_id": attempt_id, "closed": False, "changed": True,
                    "reason": "residue-drain-refreshed"}

        def quiescence(meta, **_kwargs):
            if D.tagged_residue_receipt(meta):
                return D.ProcessQuiescence("unverifiable", "post-exit-receipt-incomplete")
            return D.ProcessQuiescence("quiescent", "fixture-process-exited")

        completion_calls = []
        with mock.patch.object(JOIN, "recover_receiptless_attempt", side_effect=drain), \
             patch_split(JOIN, "attempt_process_quiescence", side_effect=quiescence), \
             mock.patch.object(JOIN, "run_route_completion", side_effect=completion_calls.append):
            receipt = JOIN.join_batch(jobs=self.jobs, parent_attempt_id="att-parent",
                                      timeout=1, interval=0.001, recover_receiptless=True)

        self.assertEqual(receipt["state"], "ready", receipt)
        self.assertEqual(receipt["children"][0]["required_action"], "inspect-done-failure")
        self.assertEqual(completion_calls, [])
        saved = JOIN.current_attempt_row(self.jobs, child.attempt_id)
        self.assertEqual(saved.status, "done")
        self.assertEqual(saved.metadata.get("note"), "completed-review-blocking")
        self.assertFalse((self.base / ".dispatch" / "completion").exists())

    def test_runtime_settlement_preserves_a_real_negative_handoff(self):
        child = self.child(verdict="FAIL", quiescent=True)
        self.jobs.write_text(child.raw + "\n")
        with mock.patch.object(JOIN, "run_route_completion") as success:
            outcome = JOIN.settle_finished_attempt(self.jobs, child)
        self.assertTrue(outcome["closed"], outcome)
        current = JOIN.exact_attempt_row(self.jobs, child.attempt_id)
        self.assertEqual(current.status, "done")
        self.assertEqual(current.metadata["note"], "dead-worker-fail")
        success.assert_not_called()

    def test_native_claude_capacity_settlement_preserves_reason_and_quota_without_rewriting_raw(self):
        child = self.child(quiescent=True, attempt_id="att-native-capacity")
        log = self.base / f"frame.{child.attempt_id}.claude.jsonl"
        reset = int(time.time()) + 3600
        log.write_text("".join(json.dumps(value) + "\n" for value in (
            {"type": "rate_limit_event", "session_id": "sid-capacity", "rate_limit_info": {
                "status": "rejected", "rateLimitType": "five_hour", "resetsAt": reset,
                "unifiedWindows": {"five_hour": {"utilization": 1}}, "isUsingOverage": False}},
            {"type": "result", "session_id": "sid-capacity", "is_error": True,
             "subtype": "success", "terminal_reason": "api_error", "api_error_status": 429},
        )), encoding="utf-8")
        meta = {**child.metadata, "worker_type": "frame", "route_id": "rt-capacity",
                "route_hash": "sha256:" + "a" * 64, "route_node": "frame",
                "model_role": "deep maker", "model_profile": "top", "harness": "claude",
                "log_file": str(log)}
        fields = child.raw.rstrip("\n").split("\t")
        fields[5] = ",".join(f"{key}={value}" for key, value in meta.items())
        child = JOIN.ChildRow(order=child.order, status=child.status, slug=child.slug,
                              attempt_id=child.attempt_id, raw="\t".join(fields), metadata=meta)
        self.jobs.write_text(child.raw + "\n", encoding="utf-8")
        raw_before = log.read_bytes()

        for observed, process in (("wait", "live"), ("recover", "unverifiable")):
            with self.subTest(process=process), patch_split(
                    JOIN, "observed_attempt_liveness",
                    return_value=SimpleNamespace(state=observed, process_state=process)):
                self.assertEqual(JOIN.close_finished_child(child, jobs=self.jobs), "typed-capacity")
            self.assertEqual(JOIN.exact_attempt_row(self.jobs, child.attempt_id).status, "open")

        with mock.patch.object(JOIN, "run_route_completion") as completion, \
             patch_split(JOIN, "observed_attempt_liveness",
                return_value=SimpleNamespace(state="reconcile-needed", process_state="quiescent")):
            result = JOIN.close_finished_child(child, jobs=self.jobs)

        self.assertEqual(result, "")
        completion.assert_not_called()
        settled = JOIN.exact_attempt_row(self.jobs, child.attempt_id)
        self.assertEqual(settled.status, "done")
        self.assertEqual(settled.metadata["note"], "dead-capacity")
        self.assertEqual(settled.metadata["failure_class"], "capacity")
        self.assertEqual(settled.metadata["reconcile_reason"],
                         "terminal-invalid:claude-result-capacity")
        self.assertEqual(settled.metadata["capacity_log"], str(log))
        self.assertEqual(int(settled.metadata["reset"]), reset)
        self.assertEqual(settled.metadata["quota_window"], "five_hour")
        self.assertEqual(settled.metadata["quota_model_scope"], "all")
        self.assertEqual(log.read_bytes(), raw_before)

        settled_row_bytes = self.jobs.read_bytes()
        self.assertFalse(D.close_attempt_row(
            self.jobs, child.attempt_id, "dead-capacity",
            evidence={"quota_window": "five_hour", "quota_model_scope": "all"},
        ))
        for key, value in (("quota_window", "one_minute"),
                           ("quota_model_scope", "another-model")):
            with self.subTest(immutable_key=key), self.assertRaises(D.DispatchContractError) as caught:
                D.annotate_attempt_row(self.jobs, child.attempt_id, {key: value})
            self.assertEqual(caught.exception.reason, "attempt-immutable-metadata-mutation")
        self.assertEqual(self.jobs.read_bytes(), settled_row_bytes)

    def test_a_receipt_settles_only_an_open_stage_child_that_finished_with_a_readable_pass(self):
        """A1 F17: the runtime, not the parent, closes a finished PASS still open at delivery."""
        cases = {
            "pass": (self.child(quiescent=True, attempt_id="att-pass"), 1),
            "fail": (self.child(quiescent=True, verdict="FAIL", attempt_id="att-fail"), 0),
            "live": (self.child(quiescent=False, attempt_id="att-live"), 0),
            "no-artifact": (self.child(quiescent=True, artifact=None, attempt_id="att-noart"), 0),
        }
        owner = self.child(quiescent=True, attempt_id="att-owner")
        owner_fields = owner.raw.split("\t")
        owner_fields[5] += ",worker_type=owner"
        rows = [row.raw for row, _ in cases.values()] + ["\t".join(owner_fields)]
        self.jobs.write_text("\n".join(rows) + "\n")
        for name, (row, calls) in {**cases, "owner": (owner, 0)}.items():
            with self.subTest(name), mock.patch.object(
                    JOIN, "settle_finished_attempt", return_value={"closed": True}) as settle:
                JOIN.receipt_with_delivery_observability(
                    {"children": [{"attempt_id": row.attempt_id, "required_action": "complete-open"}]},
                    jobs=self.jobs)
            self.assertEqual(settle.call_count, calls, name)

    def test_route_bound_child_is_closed_through_the_completion_path(self):
        calls: list[list[str]] = []

        def fake_completion(command):
            calls.append(command)
            return ""

        real = JOIN.run_route_completion
        JOIN.run_route_completion = fake_completion
        try:
            reason = JOIN.close_finished_child(self.child(), jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(len(calls), 1)
        command = calls[0]
        self.assertIn("complete", command)
        self.assertIn("capability-route.py", " ".join(command))
        # exact attempt metadata, not a bare mark-done
        for flag in ("--attempt-id", "--node", "--evidence", "--jobs",
                     "--execution-surface", "--fallback-hop"):
            self.assertIn(flag, command)
        self.assertNotIn("--mark-done", command)

    def test_f_subsession_closes_without_entering_the_completion_command(self):
        # Defect F. `capability-route.py complete` publishes the stage marker AND
        # closes the row in one transaction, and a sub-session must have the
        # second without the first -- it holds no stage gate authority, so the
        # command it used to run was guaranteed to fail
        # (`subsession-has-no-stage-gate-authority`) and a proven success was
        # recorded as `dead-route-completion-rejected`. Observed on
        # att-174d9f66 (w7g-s0-compat); chain indexes 2..5 never launched,
        # because `complete_subsession_stage` needs every slice to be a PASS.
        calls: list[list[str]] = []

        def fake_completion(command):
            calls.append(command)
            return "completion-rejected"

        slice_row = self.child(
            quiescent=True, subsession=True, attempt_id="att-slice"
        )
        self.jobs.write_text(slice_row.raw + "\n", encoding="utf-8")
        real = JOIN.run_route_completion
        JOIN.run_route_completion = fake_completion
        try:
            reason = JOIN.close_finished_child(slice_row, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(
            calls, [], "a sub-session must never reach the completion command"
        )
        row = [
            line for line in self.jobs.read_text(encoding="utf-8").splitlines()
            if "att-slice" in line
        ]
        self.assertEqual(len(row), 1)
        fields = row[0].split("\t")
        metadata = dict(
            part.split("=", 1) for part in fields[5].split(",") if "=" in part
        )
        self.assertEqual(fields[1], "done")
        self.assertEqual(metadata.get("note"), JOIN.SUBSESSION_NOTE)
        self.assertEqual(metadata.get("failure_class"), "pass")
        self.assertEqual(
            metadata.get("classifier_source"), "completion-join-subsession-terminal-v1"
        )
        # And the note this produces is one `complete_subsession_stage` accepts,
        # which is the whole point -- the chain can now aggregate.
        self.assertIn(metadata["note"], JOIN.SUCCESS_NOTES)

    def test_f_subsession_still_needs_real_terminal_evidence(self):
        # The closure is evidence-bound like every other: a live or unverifiable
        # process keeps the row open, and a missing artifact is never invented.
        live = self.child(subsession=True, attempt_id="att-live")
        self.jobs.write_text(live.raw + "\n", encoding="utf-8")
        reason = JOIN.close_finished_child(live, jobs=self.jobs)
        self.assertEqual(reason, "subsession-not-quiescent")
        self.assertNotIn(
            "\tdone\t", self.jobs.read_text(encoding="utf-8"),
            "a non-quiescent slice must not be closed",
        )
        # A slice whose envelope names no readable artifact is closed as a typed
        # invalid-envelope death by the pre-existing branch above -- it must never
        # be booked as a sub-session *success*, which is the only thing the new
        # branch is allowed to produce.
        #
        # This pins the guard, NOT the surrounding policy. A slice that declares
        # `artifact: -` (which the worker kernel permits) takes the same branch
        # and so cannot reach a terminal at all, identically to main. Whether a
        # slice may legitimately be artifact-less is a spec question, not
        # something this test settles -- see SD-OPEN-37's neighbourhood.
        noart = self.child(
            quiescent=True, subsession=True, artifact=None, attempt_id="att-noart"
        )
        self.jobs.write_text(noart.raw + "\n", encoding="utf-8")
        JOIN.close_finished_child(noart, jobs=self.jobs)
        text = self.jobs.read_text(encoding="utf-8")
        self.assertNotIn(f"note={JOIN.SUBSESSION_NOTE}", text)
        self.assertIn("note=dead-invalid-envelope", text)

    def test_f_ordinary_stage_row_is_unaffected(self):
        # Control: a stage owner row still goes through the completion command.
        # Without this the sub-session branch could swallow every closure.
        calls: list[list[str]] = []
        stage_row = self.child(quiescent=True, attempt_id="att-stage")
        self.jobs.write_text(stage_row.raw + "\n", encoding="utf-8")
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: (calls.append(command) or "")
        try:
            reason = JOIN.close_finished_child(stage_row, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(len(calls), 1)

    def test_absent_terminal_evidence_never_invents_completion(self):
        row_without_log = self.child()
        row_without_log.metadata["log_file"] = str(self.base / "missing.jsonl")
        called = []
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: called.append(command) or ""
        try:
            reason = JOIN.close_finished_child(row_without_log, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertTrue(reason.startswith("terminal-"), reason)
        self.assertEqual(called, [])

    def test_child_without_an_artifact_stays_open(self):
        reason = JOIN.close_finished_child(self.child(artifact=None), jobs=self.jobs)
        self.assertTrue(reason.startswith("evidence-"), reason)

    def test_non_route_bound_child_is_left_to_the_harvest_path(self):
        reason = JOIN.close_finished_child(self.child(route=False), jobs=self.jobs)
        self.assertEqual(reason, "not-route-bound")

    def test_rejected_completion_keeps_the_child_unresolved(self):
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: "completion-rejected"
        try:
            outcomes = JOIN.reconcile_finished_children(
                {"att-child": self.child()}, {"att-child"}, jobs=self.jobs
            )
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(outcomes, {"att-child": "completion-rejected"})

    def test_wrapper_reaped_pass_failure_closes_typed_instead_of_ghosting(self):
        child = self.child(quiescent=True)
        self.jobs.write_text(child.raw + "\n", encoding="utf-8")
        calls = []
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: calls.append(command) or "completion-rejected"
        try:
            reason = JOIN.close_wrapper_pass(child, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "completion-rejected")
        self.assertEqual(len(calls), 2)
        text = self.jobs.read_text(encoding="utf-8")
        self.assertIn("\tdone\t", text)
        self.assertIn("note=dead-route-completion-rejected", text)
        self.assertIn("failure_class=contract", text)
        self.assertNotIn("completed-marker", text)

    # -- Phase 3 (plan.md, round_1 finding 1): typed BLOCKED/FAIL closure ----

    def test_quiescent_blocked_row_with_readable_artifact_closes_typed_never_completes(self):
        # round_1 finding 1: a readable artifact must NOT reach route
        # completion when the verdict is BLOCKED — this is the exact ordering
        # bug the arbiter flagged (readable branch was unguarded).
        row = self.child(verdict="BLOCKED", quiescent=True)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        calls = []
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: calls.append(command) or ""
        try:
            reason = JOIN.close_finished_child(row, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(calls, [], "route completion must never run for a BLOCKED verdict")
        lines = self.jobs.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("done", lines[0])
        self.assertIn("dead-worker-blocked", lines[0])
        self.assertIn("completion-join-terminal-verdict-v1", lines[0])
        self.assertFalse(
            (self.base / ".dispatch" / "completion").exists(),
            "a typed BLOCKED closure must never create a completion marker",
        )

    def test_quiescent_fail_row_with_readable_artifact_closes_typed_never_completes(self):
        row = self.child(verdict="FAIL", quiescent=True)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        calls = []
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: calls.append(command) or ""
        try:
            reason = JOIN.close_finished_child(row, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(calls, [], "route completion must never run for a FAIL verdict")
        lines = self.jobs.read_text(encoding="utf-8").strip().splitlines()
        self.assertIn("dead-worker-fail", lines[0])
        self.assertIn("completion-join-terminal-verdict-v1", lines[0])

    def test_review_worker_fail_with_artifact_closes_completed_review_blocking(self):
        # OPERATIONS §5.10 owner-closure extension: the join books a reviewer's
        # blocking-findings FAIL as a finished review, seals the artifact it
        # named on the row, and still never runs route completion for it.
        row = self.child(verdict="FAIL", artifact="round_1.md", quiescent=True)
        row.metadata["worker_type"] = "review"
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        calls = []
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: calls.append(command) or ""
        try:
            reason = JOIN.close_finished_child(row, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(calls, [], "route completion must never run for a FAIL verdict")
        line = self.jobs.read_text(encoding="utf-8").strip().splitlines()[0]
        self.assertIn("note=completed-review-blocking", line)
        self.assertNotIn("dead-worker-fail", line)
        self.assertIn("reconcile_reason=typed-review-blocking", line)
        self.assertIn("classifier_source=completion-join-terminal-verdict-v1", line)
        self.assertIn("review_artifact_b64=", line)
        # B47-3: this classifier source stays unlabeled on the verdict axis
        self.assertNotIn("failure_class=", line)

    def test_review_worker_fail_without_artifact_stays_a_dead_worker(self):
        row = self.child(verdict="FAIL", artifact=None, quiescent=True)
        row.metadata["worker_type"] = "review"
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        reason = JOIN.close_finished_child(row, jobs=self.jobs)
        self.assertEqual(reason, "")
        line = self.jobs.read_text(encoding="utf-8").strip().splitlines()[0]
        self.assertIn("dead-worker-fail", line)
        self.assertNotIn("completed-review-blocking", line)

    def test_blocked_row_without_readable_artifact_also_closes_typed(self):
        # The pre-existing branch (no readable artifact) must keep closing
        # BLOCKED/FAIL typed too, not just the new readable-artifact branch.
        row = self.child(verdict="BLOCKED", artifact=None, quiescent=True)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        reason = JOIN.close_finished_child(row, jobs=self.jobs)
        self.assertEqual(reason, "")
        lines = self.jobs.read_text(encoding="utf-8").strip().splitlines()
        self.assertIn("dead-worker-blocked", lines[0])

    def test_b47_3_invalid_envelope_sets_class_and_ledger_delta_one(self):
        # §4 (2)-A: `_close_invalid_envelope_child()` binds `failure_class`
        # on `classifier_source`, not unconditionally -- only the default
        # `completion-join-invalid-envelope-v1` path (a malformed handoff)
        # gets the label, and it also writes exactly one W5 degradation row.
        row = self.child(quiescent=True)
        row.metadata["route_id"] = "rt-b47-3"
        row.metadata["route_hash"] = "sha256:b47-3"
        log = Path(row.metadata["log_file"])
        log.write_text(
            json.dumps({"type": "system", "subtype": "init"}) + "\n"
            + json.dumps({
                "type": "result", "subtype": "error", "is_error": True,
                "result": "boom",
            }) + "\n",
            encoding="utf-8",
        )
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        reason = JOIN.close_finished_child(row, jobs=self.jobs)
        self.assertEqual(reason, "")
        text = self.jobs.read_text(encoding="utf-8")
        self.assertIn("dead-invalid-envelope", text)
        self.assertIn("failure_class=invalid-envelope", text)
        ledger_path = self.base / "degradations" / "rt-b47-3.jsonl"
        self.assertTrue(ledger_path.exists())
        lines = ledger_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1, "delta must be exactly one ledger row")
        ledger_row = json.loads(lines[0])
        self.assertEqual(ledger_row["writer"], "dispatch_completion_join.py")
        self.assertEqual(ledger_row["reason"], "invalid-envelope")
        self.assertEqual(ledger_row["route_id"], "rt-b47-3")
        self.assertEqual(ledger_row["route_hash"], "sha256:b47-3")

    def test_b47_3_dead_missing_result_never_gets_the_invalid_envelope_class(self):
        # A-34: a distinct classifier_source (missing-result) must not carry
        # the `invalid-envelope` failure_class or write a ledger row -- only
        # the default classifier does (Appendix A regression guard).
        row = self.child(quiescent=True)
        row.metadata["route_id"] = "rt-b47-3-missing"
        row.metadata["log_file"] = ""
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        reason = JOIN.close_finished_child(row, jobs=self.jobs)
        self.assertEqual(reason, "")
        text = self.jobs.read_text(encoding="utf-8")
        self.assertIn("dead-missing-result", text)
        self.assertNotIn("failure_class=invalid-envelope", text)
        ledger_path = self.base / "degradations" / "rt-b47-3-missing.jsonl"
        self.assertFalse(ledger_path.exists())

    def test_close_finished_child_opencode_capacity(self):
        # plan.md item 5: `missing_result_terminal` (S2) now backs the
        # route-bound absent-envelope branch too, so an OpenCode attempt that
        # leaves no result envelope but binds to one session-scoped usage-limit
        # ERROR line in the server log closes typed dead-capacity instead of
        # the generic dead-missing-result. Red-before: the prior unconditional
        # note="dead-missing-result"/classifier_source="completion-join-missing-
        # result-v1" call never looked at the OpenCode server log.
        attempt_id = "att-opencode-join-capacity"
        row = self.child(quiescent=True, attempt_id=attempt_id)
        row.metadata["harness"] = "opencode"
        log = Path(row.metadata["log_file"])
        log.write_text(
            json.dumps({"type": "step_start", "sessionID": "ses_joincap111"}) + "\n",
            encoding="utf-8",
        )
        server_log_dir = (
            self.base / ".dispatch" / "opencode-runtime" / attempt_id
            / "data" / "opencode" / "log"
        )
        server_log_dir.mkdir(parents=True)
        server_log = server_log_dir / "opencode.log"
        server_log.write_text(
            json.dumps({
                "level": "ERROR", "time": "2026-08-09T00:00:05Z",
                "session": {"id": "ses_joincap111"},
                "error": {"error": "Monthly usage limit reached. Resets in 13 days"},
            }) + "\n",
            encoding="utf-8",
        )
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        reason = JOIN.close_finished_child(row, jobs=self.jobs)
        self.assertEqual(reason, "")
        text = self.jobs.read_text(encoding="utf-8")
        self.assertIn("note=dead-capacity", text)
        self.assertIn("failure_class=capacity", text)
        self.assertIn(f"capacity_log={server_log}", text)

    def test_close_finished_child_keeps_the_classified_kind_for_invalid_and_capacity(self):
        from dispatch_contract_base import _terminal_delivery_receipt

        claude = {"type": "result", "is_error": True, "stop_reason": "refusal", "api_error_status": 200}
        cases = (
            ("claude", "stage", claude, "dead-invalid-envelope", "refusal"),
            ("claude", "frame", claude, "dead-invalid-envelope", "refusal"),
            ("opencode", "review", {"type": "result", "runtime": "opencode", "is_error": True,
                "error": {"name": "APIError", "status": 429}}, "dead-capacity", "APIError"),
            ("codex", "review", {"type": "dispatch.supervisor.turn.failed",
                "codex_error_info": "usageLimitExceeded"}, "dead-capacity", "usageLimitExceeded"),
        )
        for harness, worker, event, note, kind in cases:
            with self.subTest(harness=harness, worker=worker):
                attempt = f"att-provider-{harness}-{worker}"
                row = self.child(quiescent=True, attempt_id=attempt)
                log = self.base / f"worker.{attempt}.{harness}.jsonl"
                log.write_text(json.dumps(event) + "\n")
                meta = dict(row.metadata, harness=harness, log_file=str(log), worker_type=worker)
                if worker == "review":
                    meta.update(capability="unit", route_node="unit", dispatch_depth="1",
                                workflow_completion="runtime-v1")
                fields = row.raw.split("\t")
                fields[5] = ",".join(f"{k}={v}" for k, v in meta.items())
                self.jobs.write_text("\t".join(fields) + "\n")
                row = JOIN.exact_attempt_row(self.jobs, attempt)
                self.assertEqual(JOIN.close_finished_child(row, jobs=self.jobs), "")
                closed = JOIN.exact_attempt_row(self.jobs, attempt)
                self.assertEqual((closed.status, closed.metadata["note"]), ("done", note))
                self.assertEqual(closed.metadata.get("provider_failure_kind"), kind)
                followup = JOIN.completion_followup_text(_terminal_delivery_receipt(closed.metadata),
                                                         jobs=str(self.jobs))
                self.assertIn(f"Provider failure for {attempt} was {kind}.", followup)
                self.assertEqual("same harness and model" in followup, kind == "refusal")

    def test_close_finished_child_classification_evidence_override(self):
        # plan.md item 5: `ExactReviewClassification.evidence`, when a typed
        # classifier already computed it (e.g. the route-free review absent
        # branch calling `missing_result_terminal`), is used as-is instead of
        # the generic `review_terminal_evidence(note, reason)` derivation --
        # which would have collapsed a capacity close back to
        # failure_class=contract. Red-before: the classification branch always
        # called `review_terminal_evidence`, ignoring any richer evidence.
        row = self.child(quiescent=True, attempt_id="att-review-evidence")
        classification = JOIN.ExactReviewClassification(
            "terminal-handoff", "terminal-envelope-absent", "dead-capacity",
            "typed-close",
            {
                "classifier_source": "supervisor-terminal-v1",
                "reconcile_reason": "opencode-server-log",
                "failure_class": "capacity",
                "capacity_log": "/tmp/opencode.log",
            },
        )
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        reason = JOIN.close_finished_child(row, jobs=self.jobs, classification=classification)
        self.assertEqual(reason, "")
        text = self.jobs.read_text(encoding="utf-8")
        self.assertIn("note=dead-capacity", text)
        self.assertIn("failure_class=capacity", text)
        self.assertIn("capacity_log=/tmp/opencode.log", text)

    def test_live_process_blocked_row_stays_open(self):
        # Quiescence precondition must not be relaxed: a still-draining
        # worker (no terminal-envelope-implied quiescence and no exited
        # process evidence) is never closed early, BLOCKED or not.
        row = self.child(verdict="BLOCKED", quiescent=False)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        before = self.jobs.read_text(encoding="utf-8")
        reason = JOIN.close_finished_child(row, jobs=self.jobs)
        self.assertNotEqual(reason, "")
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), before)

    def test_second_reconcile_pass_over_closed_row_is_a_no_op(self):
        row = self.child(verdict="BLOCKED", quiescent=True)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        first = JOIN.close_finished_child(row, jobs=self.jobs)
        self.assertEqual(first, "")
        before = self.jobs.read_text(encoding="utf-8")
        outcomes = JOIN.reconcile_finished_children(
            {"att-child": row}, {"att-child"}, jobs=self.jobs
        )
        after = self.jobs.read_text(encoding="utf-8")
        self.assertEqual(before, after, "a second pass must not mutate an already-closed row")
        self.assertIn("att-child", outcomes)

    def test_sibling_rows_stay_byte_identical_no_breadth_close(self):
        sibling = self.child(verdict="PASS", attempt_id="att-sibling", quiescent=False)
        target = self.child(verdict="BLOCKED", quiescent=True)
        self.jobs.write_text(sibling.raw + "\n" + target.raw + "\n", encoding="utf-8")
        sibling_line_before = sibling.raw
        reason = JOIN.close_finished_child(target, jobs=self.jobs)
        self.assertEqual(reason, "")
        after_lines = self.jobs.read_text(encoding="utf-8").splitlines()
        self.assertIn(sibling_line_before, after_lines, "the sibling row must be untouched (SD-77)")

    def test_marker_wins_existing_completion_not_overwritten_by_envelope_note(self):
        # SD-72: if a route/node already carries an exact completion marker,
        # a typed envelope note must never overwrite that success. This is
        # exercised at the PASS+readable path, which is unchanged by Phase 3
        # and still reaches route completion (a real marker write is the
        # completion command's own responsibility, verified untouched here).
        calls = []
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: calls.append(command) or ""
        try:
            reason = JOIN.close_finished_child(self.child(verdict="PASS"), jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(len(calls), 1)
        self.assertIn("complete", calls[0])

    def test_late_fail_and_blocked_envelopes_record_consumable_conflicts(self):
        import route_authority

        for index, verdict in enumerate(("FAIL", "BLOCKED")):
            attempt_id = f"att-late-negative-{index}"
            row = self.child(verdict="PASS", quiescent=True, attempt_id=attempt_id)
            self.jobs.write_text(row.raw + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(
                self.jobs, attempt_id, "completed-marker",
                evidence={"failure_class": "pass", "classifier_source": "fixture-marker"},
            ))
            committed = JOIN.exact_attempt_row(self.jobs, attempt_id)
            Path(row.metadata["log_file"]).write_text(
                json.dumps({"type": "system", "subtype": "init"}) + "\n"
                + json.dumps({
                    "type": "result", "subtype": "success", "is_error": False,
                    "result": f"artifact: {self.artifact / 'brief.md'}\n"
                              f"verdict: {verdict}\nblocker: late result",
                }) + "\n",
                encoding="utf-8",
            )
            reason = JOIN.close_finished_child(committed, jobs=self.jobs)
            current = JOIN.exact_attempt_row(self.jobs, attempt_id)
            self.assertEqual(reason, "terminal-evidence-conflict")
            self.assertEqual(current.status, "done")
            self.assertEqual(current.metadata.get("note"), "completed-marker")
            self.assertEqual(current.metadata.get("failure_class"), "pass")
            self.assertTrue(D.terminal_conflict_pending(current.metadata))
            decision = route_authority.decide_continuation(
                action="attempt", status=current.status, metadata=current.metadata,
                facts={"process_state": "quiescent"},
            )
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.reason, "terminal-evidence-conflict")
            conflicts = current.metadata.get("terminal_conflicts_b64")
            self.assertEqual(JOIN.close_finished_child(current, jobs=self.jobs),
                             "terminal-evidence-conflict")
            replay = JOIN.exact_attempt_row(self.jobs, attempt_id)
            self.assertEqual(replay.metadata.get("terminal_conflicts_b64"), conflicts)

    def test_pass_verdict_behaviour_unchanged(self):
        reason = JOIN.close_finished_child(self.child(artifact=None), jobs=self.jobs)
        self.assertTrue(reason.startswith("evidence-"), reason)

    def test_codex_turn_completed_blocked_envelope_closes_typed_same_as_claude(self):
        # SD-72/SD-77 require both adapter terminal forms (round_1 graft):
        # Codex's `item.completed` + `turn.completed` pair must classify and
        # close identically to the Claude `result` fixture above.
        log = self.base / "att-codex-child.codex.jsonl"
        artifact_path = self.artifact / "brief.md"
        artifact_path.write_text("evidence\n", encoding="utf-8")
        log.write_text(
            "\n".join(json.dumps(row) for row in [
                {"type": "system", "subtype": "init"},
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": f"artifact: {artifact_path}\nverdict: BLOCKED\nblocker: stuck",
                    },
                },
                {"type": "turn.completed"},
            ]) + "\n",
            encoding="utf-8",
        )
        meta = {
            "attempt_id": "att-codex-child", "attempt_schema_version": "2",
            "dispatch_depth": "2", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "harness": "codex",
            "log_file": str(log), "artifact_root": str(self.artifact),
            "route_file": str(self.base / "route.json"), "route_node": "frame",
            "launch_outcome": "reaped-before-publish",
        }
        raw = "\t".join([
            "2026-07-28T06:00:00.000000Z", "open", str(self.base), str(self.base),
            "att-codex-child-slug", ",".join(f"{k}={v}" for k, v in meta.items()),
        ])
        row = JOIN.ChildRow(
            order=0, status="open", slug="att-codex-child-slug",
            attempt_id="att-codex-child", raw=raw, metadata=meta,
        )
        self.jobs.write_text(raw + "\n", encoding="utf-8")
        calls = []
        real = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command: calls.append(command) or ""
        try:
            reason = JOIN.close_finished_child(row, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real
        self.assertEqual(reason, "")
        self.assertEqual(calls, [])
        lines = self.jobs.read_text(encoding="utf-8").strip().splitlines()
        self.assertIn("dead-worker-blocked", lines[0])


class CompleteRouteWithBudgetTest(unittest.TestCase):
    """6번: one shared budget/backoff replaces the two former one-retry seams."""

    def test_transient_retries_with_backoff_then_completes(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(kwargs.get("timeout"))
            if len(calls) < 3:
                return "completion-transient:TimeoutExpired"
            return ""

        sleeps = []
        clock_values = iter([0.0, 0.0, 0.0, 1.0, 1.0, 31.0, 31.0])
        reason = JOIN.complete_route_with_budget(
            ["cmd"], run=fake_run, sleep=sleeps.append,
            clock=lambda: next(clock_values),
        )
        self.assertEqual(reason, "")
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [15.0, 30.0])

    def test_transient_budget_exhausted_returns_last_reason(self):
        calls = []

        def always_transient(command, **kwargs):
            calls.append(1)
            return "completion-transient:OSError"

        sleeps = []
        clock = {"t": 0.0}

        def fake_clock():
            return clock["t"]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["t"] += seconds

        reason = JOIN.complete_route_with_budget(
            ["cmd"], budget_s=100.0, run=always_transient,
            sleep=fake_sleep, clock=fake_clock,
        )
        self.assertEqual(reason, "completion-transient:OSError")
        self.assertLessEqual(sum(sleeps), 100.0)
        self.assertGreater(len(calls), 1)

    def test_rejected_gets_exactly_one_retry_no_sleep(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(1)
            return "completion-rejected" if len(calls) == 1 else ""

        sleeps = []
        reason = JOIN.complete_route_with_budget(
            ["cmd"], run=fake_run, sleep=sleeps.append, clock=lambda: 0.0,
        )
        self.assertEqual(reason, "")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [])


class DeferredCompletionClosureTest(FinishedChildClosure):
    """6번 (C13 포함): the completion budget's own typed deferral, and the
    one place a caller may re-drive or must never re-close it."""

    def test_close_wrapper_pass_closes_completion_deferred_after_budget_exhausted(self):
        # `CompleteRouteWithBudgetTest` already proves the backoff/budget
        # mechanics in isolation; this integration test only needs to prove
        # what `close_wrapper_pass` does once that budget is exhausted, so
        # the budget function itself is stubbed rather than driven for real.
        row = self.child(quiescent=True)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        real_budget_fn = JOIN.complete_route_with_budget
        JOIN.complete_route_with_budget = lambda command: "completion-transient:OSError"
        try:
            reason = JOIN.close_wrapper_pass(row, jobs=self.jobs)
        finally:
            JOIN.complete_route_with_budget = real_budget_fn
        self.assertEqual(reason, "completion-transient:OSError")
        current = JOIN.exact_attempt_row(self.jobs, row.attempt_id)
        self.assertEqual(current.status, "done")
        self.assertEqual(current.metadata.get("note"), "completion-deferred")
        self.assertEqual(current.metadata.get("failure_class"), "infrastructure")
        self.assertEqual(
            current.metadata.get("classifier_source"),
            "registered-wrapper-completion-transient-v1",
        )
        self.assertNotIn("completed-marker", self.jobs.read_text(encoding="utf-8"))

    def test_close_wrapper_pass_does_not_reclose_deferred_row(self):
        row = self.child(quiescent=True)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        JOIN.reconcile_attempt_terminal(
            self.jobs, row.attempt_id, "completion-deferred",
            evidence={
                "failure_class": "infrastructure",
                "classifier_source": "registered-wrapper-completion-transient-v1",
                "reconcile_reason": "completion-transient:TimeoutExpired",
            },
        )
        deferred = JOIN.exact_attempt_row(self.jobs, row.attempt_id)
        real_run = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command, **kw: "completion-transient:TimeoutExpired"
        try:
            with mock.patch("time.sleep"):
                reason = JOIN.close_wrapper_pass(deferred, jobs=self.jobs)
        finally:
            JOIN.run_route_completion = real_run
        self.assertEqual(reason, "completion-transient:TimeoutExpired")
        text = self.jobs.read_text(encoding="utf-8")
        self.assertNotIn("terminal_conflict=1", text)
        self.assertNotIn("dead-route-completion-rejected", text)
        # still exactly the one deferred row -- no re-close appended a line
        self.assertEqual(len(text.strip().splitlines()), 1)

    def test_deferred_row_is_completed_by_next_settlement(self):
        row = self.child(quiescent=True)
        self.jobs.write_text(row.raw + "\n", encoding="utf-8")
        JOIN.reconcile_attempt_terminal(
            self.jobs, row.attempt_id, "completion-deferred",
            evidence={
                "failure_class": "infrastructure",
                "classifier_source": "registered-wrapper-completion-transient-v1",
                "reconcile_reason": "completion-transient:TimeoutExpired",
            },
        )
        deferred = JOIN.exact_attempt_row(self.jobs, row.attempt_id)
        calls = []
        real_run = JOIN.run_route_completion
        JOIN.run_route_completion = lambda command, **kw: calls.append(command) or ""
        try:
            outcome = JOIN.settle_finished_attempt(self.jobs, deferred)
        finally:
            JOIN.run_route_completion = real_run
        # The completion command actually ran again -- proof that a `done`
        # row closed `completion-deferred` is re-driven through the ordinary
        # completion path rather than short-circuited by the ordinary
        # already-closed cleanup shortcut. (Real marker publication through
        # `capability-route.py complete` is proven end-to-end separately by
        # `capability_route.test.py::test_complete_accepts_completion_deferred_row`;
        # this fake stands in for that subprocess here.)
        self.assertEqual(len(calls), 1, "a deferred done row must still be re-driven, not skipped")
        self.assertTrue(outcome["closed"], outcome)


class RefusedCompletionHandOverTest(FinishedChildClosure):
    """A finished worker whose reap watcher was lost reaches the owner.

    2026-11-12: a Codex execute worker ended its turn with a PASS naming its
    cycle output directory, `complete` refused that evidence, and its reap
    watcher had exited before the drain receipt. The join repeated the drain
    and then retried the refused completion for six hours with the row open.
    The watcher itself closes such a row typed; the join now does the same.
    """

    TERMINAL_ROWS = {
        "claude": lambda text: [{"type": "result", "subtype": "success", "is_error": False,
                                 "result": text}],
        "codex": lambda text: [{"type": "item.completed",
                                "item": {"type": "agent_message", "text": text}},
                               {"type": "turn.completed"}],
        "opencode": lambda text: [{"type": "text", "part": {"type": "text", "text": text}},
                                  {"type": "step_finish",
                                   "part": {"type": "step-finish", "reason": "stop"}}],
    }

    def harness_child(self, harness: str, *, status: str = "open") -> JOIN.ChildRow:
        attempt_id = f"att-{harness}-refused"
        # The refusal itself is stubbed at `run_route_completion`; any readable
        # in-root evidence reaches it (the observed one named a directory).
        evidence = self.artifact / "execute-report.md"
        evidence.write_text("evidence\n", encoding="utf-8")
        log = self.base / f"{attempt_id}.{harness}.jsonl"
        text = f"artifact: {evidence}\nverdict: PASS\nblocker: none"
        log.write_text("\n".join(json.dumps(item) for item in self.TERMINAL_ROWS[harness](text))
                       + "\n", encoding="utf-8")
        meta = {
            "attempt_id": attempt_id, "attempt_schema_version": "2", "dispatch_depth": "2",
            "transport": "headless", "execution_surface": "registered-headless",
            "registered_worker": "1", "fallback_hop": "cross-harness-headless",
            "harness": harness, "log_file": str(log), "artifact_root": str(self.artifact),
            "launch_outcome": "reaped-before-publish",
            "route_file": str(self.base / "route.json"), "route_node": "execute",
        }
        raw = "\t".join(["2026-11-11T21:52:17Z", status, str(self.base), str(self.base),
                         f"{attempt_id}-slug", ",".join(f"{k}={v}" for k, v in meta.items())])
        self.jobs.write_text(raw + "\n", encoding="utf-8")
        return JOIN.ChildRow(order=0, status=status, slug=f"{attempt_id}-slug",
                             attempt_id=attempt_id, raw=raw, metadata=meta)

    def completion_sequence(self, child: JOIN.ChildRow, *results: str):
        """Stub `complete`: answer each result in turn; "" commits it as `complete` does."""

        calls = []
        answers = list(results)

        def complete(command, **_kw):
            calls.append(command)
            answer = answers.pop(0) if answers else results[-1]
            if not answer:
                self.jobs.write_text(
                    self.jobs.read_text().replace("\topen\t", "\tdone\t", 1)
                    .replace("launch_outcome=", "note=completed,failure_class=pass,launch_outcome=", 1),
                    encoding="utf-8")
            return answer

        return calls, mock.patch.object(JOIN, "run_route_completion", side_effect=complete)

    def test_join_closes_a_refusal_typed_when_the_next_pass_repeats_it(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                child = self.harness_child(harness)
                calls, stub = self.completion_sequence(child, "completion-rejected")
                with stub:
                    first = JOIN.settle_finished_attempt(self.jobs, child)
                    # A first refusal may be transient: the row stays open.
                    self.assertEqual((first["closed"], first["reason"]), (False, "completion-rejected"))
                    self.assertEqual(JOIN.exact_attempt_row(self.jobs, child.attempt_id).status, "open")
                    second = JOIN.settle_finished_attempt(
                        self.jobs, child, (first["closed"], first["reason"]))
                current = JOIN.exact_attempt_row(self.jobs, child.attempt_id)
                self.assertTrue(second["closed"], second)
                self.assertEqual(second["reason"], "completion-rejected")
                self.assertEqual(current.status, "done")
                self.assertEqual(current.metadata.get("note"), "dead-route-completion-rejected")
                self.assertEqual(current.metadata.get("failure_class"), "contract")
                self.assertEqual(current.metadata.get("classifier_source"),
                                 "registered-wrapper-completion-v1")
                # Each pass is the budget's call plus its one immediate retry.
                self.assertEqual(len(calls), 4, calls)

    def test_join_closes_a_refusal_that_clears_by_the_next_pass_as_success(self):
        # Review RV-PR1561 T2: a route file unreadable for a few seconds on NAS
        # refuses `complete`, then clears; the stage must still complete.
        child = self.harness_child("codex")
        calls, stub = self.completion_sequence(child, "completion-rejected", "completion-rejected", "")
        with stub:
            first = JOIN.settle_finished_attempt(self.jobs, child)
            second = JOIN.settle_finished_attempt(self.jobs, child, (first["closed"], first["reason"]))
        current = JOIN.exact_attempt_row(self.jobs, child.attempt_id)
        self.assertFalse(first["closed"], first)
        self.assertTrue(second["closed"], second)
        self.assertEqual((current.status, current.metadata.get("note")), ("done", "completed"))
        self.assertEqual(len(calls), 3, calls)

    def test_a_refusal_keeps_its_typed_reason_and_closes_exactly_as_a_bare_one_does(self):
        # The typed word is a diagnostic: it may differ pass by pass, and the row still closes
        # on the pass that repeats a refusal, after the same four calls a bare refusal takes.
        child = self.harness_child("codex")
        late = "completion-rejected:review-source-subject-changed-before-completion"
        calls, stub = self.completion_sequence(
            child, "completion-rejected:route-busy", "completion-rejected:route-busy", late)
        with stub:
            first = JOIN.settle_finished_attempt(self.jobs, child)
            self.assertEqual((first["closed"], first["reason"]), (False, "completion-rejected:route-busy"))
            self.assertEqual(JOIN.exact_attempt_row(self.jobs, child.attempt_id).status, "open")
            self.assertEqual(len(calls), 2, calls)
            second = JOIN.settle_finished_attempt(self.jobs, child, (first["closed"], first["reason"]))
        current = JOIN.exact_attempt_row(self.jobs, child.attempt_id)
        self.assertEqual((second["closed"], second["reason"]), (True, late))
        self.assertEqual((current.status, current.metadata.get("note"), current.metadata.get("failure_class")),
                         ("done", "dead-route-completion-rejected", "contract"))
        self.assertEqual(current.metadata.get("reconcile_reason"), late)
        self.assertEqual(len(calls), 4, calls)
        # A typed refusal after a different earlier outcome stays open, as a bare one does.
        for previous in (None, (False, "completion-transient:TimeoutExpired"), (True, late)):
            with self.subTest(previous=previous):
                child = self.harness_child("codex")
                _calls, stub = self.completion_sequence(child, late)
                with stub:
                    outcome = JOIN.settle_finished_attempt(self.jobs, child, previous)
                self.assertFalse(outcome["closed"], outcome)

    def test_the_typed_reason_is_the_refusals_last_typed_line_or_nothing(self):
        def refused(stderr, code=64):
            return JOIN.subprocess.CompletedProcess(["complete"], code, "", stderr)

        for stderr, expected in (
                ("capability-route: review-source-subject-changed-before-completion:att-1\n",
                 "completion-rejected:review-source-subject-changed-before-completion"),
                ("capability-route: route-state-busy\ncapability-route: next_action=same-command retry_when=idle\n",
                 "completion-rejected:route-state-busy"),
                ("warning: slow read\ncapability-route: terminal-gate-unproven route_id=rt-1 reasons={}\n",
                 "completion-rejected:terminal-gate-unproven"),
                ("capability-route: " + "a-" * 60 + "z\n", "completion-rejected:" + ("a-" * 60 + "z")[:80]),
                # No typed line: a sentence, a traceback, nothing at all.
                ("capability-route: complete requires --route and --evidence\n", "completion-rejected"),
                ("capability-route: route already closed\n", "completion-rejected"),
                # A path or a dotted id is not a typed word, even where it starts like one.
                ("capability-route: att-1a2b.json unreadable\n", "completion-rejected"),
                ("capability-route: some-dir/x missing\n", "completion-rejected"),
                # Only the last line counts: a later typed line wins, and a plain last line is
                # no reason at all -- never the word of a warning printed before it.
                ("capability-route: first-word\ncapability-route: second-word\n",
                 "completion-rejected:second-word"),
                ("capability-route: review-self-disposition-original-claim-unverified\n"
                 "capability-route: [Errno 2] No such file or directory: '/x'\n", "completion-rejected"),
                ("Traceback (most recent call last):\n  File x\nValueError: boom\n", "completion-rejected"),
                ("", "completion-rejected"), (None, "completion-rejected")):
            with self.subTest(stderr=stderr), \
                 mock.patch.object(JOIN.subprocess, "run", return_value=refused(stderr)):
                reason = JOIN.run_route_completion(["complete"])
                self.assertEqual(reason, expected)
                self.assertEqual(JOIN.completion_reason_base(reason), "completion-rejected")
        with mock.patch.object(JOIN.subprocess, "run", return_value=refused("capability-route: late-note\n", 0)):
            self.assertEqual(JOIN.run_route_completion(["complete"]), "")
        for other in ("", "completion-transient:OSError", "completion-subsession-close-refused", "evidence-absent"):
            self.assertEqual(JOIN.completion_reason_base(other), other)

    def test_a_different_earlier_outcome_does_not_close_the_refusal(self):
        child = self.harness_child("codex")
        for previous in (None, (False, "completion-transient:TimeoutExpired"),
                         (False, "terminal-commit-unconfirmed"), (True, "completion-rejected")):
            with self.subTest(previous=previous):
                _calls, stub = self.completion_sequence(child, "completion-rejected")
                with stub:
                    outcome = JOIN.settle_finished_attempt(self.jobs, child, previous)
                self.assertFalse(outcome["closed"], outcome)
                self.assertEqual(JOIN.exact_attempt_row(self.jobs, child.attempt_id).status, "open")

    def test_watcher_keeps_its_two_completion_attempts_before_the_typed_close(self):
        # The reap watcher's sequence (`dispatch-reap-watch.py`): one shared
        # step, then its second completion attempt that closes typed.
        def watcher(child):
            row = JOIN.exact_attempt_row(self.jobs, child.attempt_id)
            if JOIN.close_reaped_child(row, jobs=self.jobs).startswith("completion-"):
                JOIN.close_reaped_child(row, jobs=self.jobs, refused_before=True)
            return JOIN.exact_attempt_row(self.jobs, child.attempt_id)

        child = self.harness_child("codex")
        calls, stub = self.completion_sequence(child, "completion-rejected", "completion-rejected", "")
        with stub:
            current = watcher(child)
        self.assertEqual((current.status, current.metadata.get("note")), ("done", "completed"))
        self.assertEqual(len(calls), 3, calls)

        child = self.harness_child("codex")
        calls, stub = self.completion_sequence(child, "completion-rejected")
        with stub:
            current = watcher(child)
        self.assertEqual(current.metadata.get("note"), "dead-route-completion-rejected")
        self.assertEqual(len(calls), 4, calls)

    def test_join_hands_the_refused_pass_to_its_owner_instead_of_waiting(self):
        child = self.harness_child("codex")
        fields = child.raw.split("\t")
        fields[5] += ",parent_attempt_id=att-parent"
        self.jobs.write_text("\t".join(fields) + "\n", encoding="utf-8")
        initial = JOIN.current_children(self.jobs, "att-parent")
        calls = []
        with mock.patch.object(JOIN, "run_route_completion",
                               side_effect=lambda command, **_kw: calls.append(command)
                               or "completion-rejected"), \
             mock.patch.object(dispatch_supervision, "materialize", return_value=[]) as notice:
            receipt = JOIN._join_snapshot(
                jobs=self.jobs, initial=initial,
                refresh=lambda _attempts: JOIN.current_children(self.jobs, "att-parent"),
                identity={"parent_attempt_id": "att-parent"}, interval=0.01, timeout=8.0,
                liveness_command=None, liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=self.jobs,
                settlement=lambda row, previous=None: JOIN.settle_finished_attempt(
                    self.jobs, row, previous),
            )
        self.assertEqual(receipt["state"], "ready", receipt)
        self.assertEqual(receipt["children"][0]["status"], "done", receipt)
        self.assertEqual(JOIN.exact_attempt_row(self.jobs, child.attempt_id).metadata.get("note"),
                         "dead-route-completion-rejected")
        # Closed on the second settlement pass, not retried pass after pass.
        self.assertEqual(len(calls), 4, calls)
        notice.assert_not_called()

    def lost_watcher_child(self, harness: str) -> JOIN.ChildRow:
        """`harness_child`, launched detached, whose post-exit watcher has already ended."""
        child = self.harness_child(harness)
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait(timeout=10)
        fields = child.raw.split("\t")
        fields[5] += (f",launch_lifecycle=detached,reap_watch=post-exit,reap_watch_pid={ended.pid}"
                      f",route_id=rt-readiness,route_hash=sha256:readiness,parent_attempt_id=att-parent"
                      f",parent_completion_delivery=claude-parent-runtime,parent_sid=sess-{harness}")
        self.jobs.write_text("\t".join(fields) + "\n", encoding="utf-8")
        return JOIN.exact_attempt_row(self.jobs, child.attempt_id)

    def test_readiness_closes_a_lost_watchers_refused_pass_typed_in_one_wait(self):
        # Nothing carries a readiness pass's earlier refusal to the next one (a steward pass
        # and a hook's process each start fresh), so the wait repeats it at once, as the
        # watcher does with its second attempt, and the parent is told of the typed close.
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                child = self.lost_watcher_child(harness)
                calls, stub = self.completion_sequence(child, "completion-rejected")
                with stub:
                    receipt = JOIN.join_selected_attempts(
                        jobs=self.jobs, expected_attempts={child.attempt_id}, recover=False)
                current = JOIN.exact_attempt_row(self.jobs, child.attempt_id)
                self.assertEqual((current.status, current.metadata.get("note")),
                                 ("done", "dead-route-completion-rejected"))
                self.assertEqual(receipt["children"][0]["status"], "done", receipt)
                self.assertEqual(len(calls), 4, calls)
                records = list(JOIN.pending_delivery.record_directory(self.base, f"sess-{harness}")
                               .glob("delivery-*.json"))
                self.assertEqual(len(records), 1, records)

    def test_a_codex_parents_settling_join_already_closes_a_lost_watchers_pass(self):
        # A Codex parent's completion sidecar (`codex-managed-completion.py`) joins its
        # session's children with settlement; that path takes the same row unchanged.
        child = self.lost_watcher_child("codex")
        fields = child.raw.split("\t")
        fields[5] = (fields[5].replace("dispatch_depth=2", "dispatch_depth=1")
                     .replace("parent_completion_delivery=claude-parent-runtime",
                              "parent_completion_delivery=codex-native-queue") + ",launch_claimed=1")
        self.jobs.write_text("\t".join(fields) + "\n", encoding="utf-8")
        calls, stub = self.completion_sequence(child, "")
        with stub:
            receipt = JOIN.join_session_batch(
                jobs=self.jobs, parent_session_id="sess-codex", expected_attempts={child.attempt_id},
                parent_completion_delivery="codex-native-queue", recover_receiptless=True,
                interval=0.05, timeout=5)
        self.assertEqual(receipt["children"][0]["status"], "done", receipt)
        self.assertEqual(len(calls), 1, calls)

    def test_readiness_writes_nothing_for_a_row_without_a_recorded_watcher(self):
        # A foreground or older row: its own writer closes it; the read-only wait stays read-only.
        child = self.harness_child("codex")
        before = self.jobs.read_bytes()
        with mock.patch.object(JOIN, "run_route_completion") as complete:
            receipt = JOIN.join_selected_attempts(
                jobs=self.jobs, expected_attempts={child.attempt_id}, recover=False)
        complete.assert_not_called()
        self.assertEqual(receipt["children"][0]["status"], "open", receipt)
        self.assertEqual(self.jobs.read_bytes(), before)

    def test_a_reason_other_than_a_completion_refusal_keeps_the_row_open(self):
        child = self.harness_child("codex")
        for reason in ("subsession-not-quiescent", "evidence-absent", "pending"):
            with self.subTest(reason=reason), \
                 mock.patch.object(JOIN, "close_finished_child", return_value=reason), \
                 mock.patch.object(JOIN, "reconcile_attempt_terminal") as close:
                self.assertEqual(
                    JOIN.close_reaped_child(child, jobs=self.jobs, refused_before=reason), reason)
                close.assert_not_called()
        self.assertEqual(JOIN.exact_attempt_row(self.jobs, child.attempt_id).status, "open")

    def test_a_closed_row_is_never_reclosed_by_the_shared_step(self):
        child = self.harness_child("codex", status="done")
        with mock.patch.object(JOIN, "close_finished_child", return_value="completion-rejected"), \
             mock.patch.object(JOIN, "reconcile_attempt_terminal") as close:
            self.assertEqual(JOIN.close_reaped_child(child, jobs=self.jobs, refused_before=True),
                             "completion-rejected")
        close.assert_not_called()

    def test_a_row_closed_by_another_writer_meanwhile_is_not_rewritten(self):
        # Review RV-PR1561 R2: the join closed the row dead while the watcher's
        # budget was still running; its later transient end must not write
        # `completion-deferred` over it (a terminal conflict).
        child = self.harness_child("codex")
        self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t", 1).replace(
            "launch_outcome=", "note=dead-route-completion-rejected,failure_class=contract,"
            "launch_outcome=", 1), encoding="utf-8")
        before = self.jobs.read_bytes()
        for reason in ("completion-transient:TimeoutExpired", "completion-rejected"):
            with self.subTest(reason=reason), \
                 mock.patch.object(JOIN, "close_finished_child", return_value=reason), \
                 mock.patch.object(JOIN, "reconcile_attempt_terminal") as close:
                # `child` is the caller's earlier, still-open read of the row.
                self.assertEqual(JOIN.close_reaped_child(child, jobs=self.jobs, refused_before=True),
                                 reason)
                close.assert_not_called()
        self.assertEqual(self.jobs.read_bytes(), before)


class BlockedChildNoticeTest(FinishedChildClosure):
    """A BLOCKED child's notice carries the blocker line its worker wrote.

    2026-11-27: a fix worker made its commit, failed only at push and ended
    BLOCKED, naming the push failure on its blocker line. Its parent's notice said
    `inspect-done-failure` and nothing more, so the reason took a log read. The
    notice now carries that line, escaped and bounded like a PASS note; every
    other notice keeps its bytes.
    """

    TERMINAL_ROWS = RefusedCompletionHandOverTest.TERMINAL_ROWS

    def closed_child(self, harness: str, verdict: str = "BLOCKED", blocker: str = "none") -> dict:
        from dispatch_supervisor_terminal import classify_supervisor_log
        self.count = getattr(self, "count", 0) + 1
        attempt_id = unique_attempt_id(f"att-{harness}-{verdict.lower()}-{self.count}")
        report = self.artifact / f"{attempt_id}.md"
        report.write_text("report\n", encoding="utf-8")
        log = self.base / f"{attempt_id}.{harness}.jsonl"
        text = f"artifact: {report}\nverdict: {verdict}\nblocker: {blocker}"
        log.write_text("\n".join(json.dumps(item) for item in self.TERMINAL_ROWS[harness](text))
                       + "\n", encoding="utf-8")
        # The row is closed as the terminal classifier reads this same log.
        terminal = classify_supervisor_log(log, harness)
        meta = {"attempt_id": attempt_id, "attempt_schema_version": "2", "dispatch_depth": "2",
                "harness": harness, "log_file": str(log), "artifact_root": str(self.artifact),
                "note": terminal.note, "failure_class": terminal.failure_class}
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write("\t".join(["2026-11-27T03:24:00Z", "done", str(self.base), str(self.base),
                                    f"{attempt_id}-slug", ",".join(f"{k}={v}" for k, v in meta.items())])
                         + "\n")
        return meta

    def notices(self, meta: dict) -> tuple[str, str]:
        """(the notice now, the notice without per-child lines -- main's bytes for a non-provider failure)."""
        from dispatch_contract_base import _terminal_delivery_receipt
        receipt = _terminal_delivery_receipt(meta)
        return (JOIN.completion_followup_text(receipt, jobs=str(self.jobs)),
                JOIN.completion_followup_text(receipt, jobs=str(self.jobs), include_provider_failure=False))

    def test_a_blocked_child_notice_carries_its_blocker_line_on_every_harness(self):
        from codex_dispatch_terminal import _escape_and_bound
        blocker = ("push failed after commit: could not read Username\t\x1b[31m \x7f "
                   + "x" * 700)
        expected = _escape_and_bound(blocker)[0]
        self.assertLessEqual(len(expected.encode("utf-8")), 512)
        self.assertNotIn("x" * 700, expected)
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                meta = self.closed_child(harness, blocker=blocker)
                self.assertEqual((meta["note"], meta["failure_class"]), ("dead-worker-blocked", "blocked"))
                current, previous = self.notices(meta)
                line = f"Blocker reported by {meta['attempt_id']}: {expected}"
                # One added line in front; the rest is the notice as it was.
                self.assertEqual(current, line + "\n" + previous)
                self.assertTrue(line.startswith(f"Blocker reported by {meta['attempt_id']}: push failed after commit: "
                                                "could not read Username\\t\\x1b[31m\\u2028\\x7f x"), line)
                self.assertFalse(any(ord(char) < 32 or ord(char) in (127, 0x2028) for char in line), line)
                self.assertEqual(len(current.splitlines()), len(previous.splitlines()) + 1)

    def test_an_empty_or_none_blocker_leaves_the_notice_unchanged(self):
        for harness in ("claude", "codex", "opencode"):
            for blocker in ("none", "-"):
                with self.subTest(harness=harness, blocker=blocker):
                    meta = self.closed_child(harness, blocker=blocker)
                    self.assertEqual(meta["note"], "dead-worker-blocked")
                    current, previous = self.notices(meta)
                    self.assertEqual(current, previous)
                    self.assertNotIn("Blocker reported by", current)

    def test_fail_pass_and_provider_failure_notices_are_unchanged(self):
        for harness in ("claude", "codex", "opencode"):
            for verdict, blocker in (("FAIL", "two tests fail"), ("PASS", "none")):
                with self.subTest(harness=harness, verdict=verdict):
                    meta = self.closed_child(harness, verdict, blocker)
                    self.assertNotEqual(meta["note"], "dead-worker-blocked")
                    current, previous = self.notices(meta)
                    self.assertEqual(current, previous)
                    self.assertNotIn("Blocker reported by", current)
        # A provider failure keeps its own line and gains none.
        meta = self.closed_child("claude", blocker="push failed")
        self.jobs.write_text(self.jobs.read_text().replace(
            f"attempt_id={meta['attempt_id']},", f"attempt_id={meta['attempt_id']},provider_failure_kind=refusal,"),
            encoding="utf-8")
        current, previous = self.notices(meta)
        self.assertEqual(current.splitlines()[0], f"Provider failure for {meta['attempt_id']} was refusal.")
        self.assertNotIn("Blocker reported by", current)

    def test_a_missing_or_unreadable_log_or_row_leaves_the_notice_unchanged(self):
        cases = {
            "missing": lambda log: log.unlink(),
            "directory": lambda log: (log.unlink(), log.mkdir()),
            "not-json": lambda log: log.write_text("artifact: -\nverdict: BLOCKED\nblocker: push failed\n"),
            "not-utf8": lambda log: log.write_bytes(b"\xff\xfe\x00" * 8),
        }
        for case, damage in cases.items():
            with self.subTest(case=case):
                meta = self.closed_child("codex", blocker="push failed")
                damage(Path(meta["log_file"]))
                current, previous = self.notices(meta)
                self.assertEqual(current, previous)
                self.assertNotIn("Blocker reported by", current)
        with self.subTest(case="row-absent"):
            meta = self.closed_child("codex", blocker="push failed")
            self.jobs.write_text("", encoding="utf-8")
            current, previous = self.notices(meta)
            self.assertEqual(current, previous)
            self.assertNotIn("Blocker reported by", current)


class StageAdvanceReceiptNegotiationTest(unittest.TestCase):
    """SD-110 plan.md §6 A-18 (receipt v1/v2 byte-identity for un-negotiated
    consumers, proved with golden-byte comparison rather than mere successful
    decode) and A-19 (every refusal reason still delivers a receipt that is
    byte-identical to pre-SD-110, regardless of whether the consumer has
    negotiated the v3 schema)."""

    def _record(self, *, outcome, reason=""):
        advanced = outcome == "advanced"
        return {
            "schema_version": 1,
            "stage_advance_id": "sadv-" + "0" * 64,
            "route_id": "rt-0000000000000000",
            "route_hash": "sha256:" + "0" * 64,
            "predecessor_node": "plan",
            "predecessor_terminal_attempt_id": "att-plan",
            "successor_node": "execute" if advanced else None,
            "successor_attempt_id": "att-execute" if advanced else None,
            "claim_key": (
                ["sha256:" + "0" * 64, "execute", 0] if advanced else None
            ),
            "brief_template_digest": ("sha256:" + "1" * 64) if advanced else "",
            "outcome": outcome,
            "reason": reason,
            "registered": advanced,
            "started": advanced,
            "child_spawned": advanced,
        }

    def test_stage_advance_receipt_block_is_the_flat_record_shape(self):
        record = self._record(outcome="advanced")
        block = JOIN.stage_advance_receipt_block(record)
        self.assertEqual(set(block), set(JOIN.STAGE_ADVANCE_RECEIPT_FIELDS))
        expected = {
            field: record[field] for field in JOIN.STAGE_ADVANCE_RECEIPT_FIELDS
        }
        self.assertEqual(
            json.dumps(block, sort_keys=True), json.dumps(expected, sort_keys=True)
        )

    def test_a18_recordless_or_refused_receipt_is_byte_identical(self):
        receipt = {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": "att-parent",
            "children": [],
        }
        golden = json.dumps(receipt, sort_keys=True)
        # no stage-advance attempt this delivery.
        out = JOIN.receipt_with_stage_advance(receipt, stage_advance_record=None)
        self.assertIs(out, receipt)
        self.assertEqual(json.dumps(out, sort_keys=True), golden)
        # a refused record is equally inert -- no separate "negotiated" flag
        # can make a refused outcome carry the v3 block.
        out = JOIN.receipt_with_stage_advance(
            receipt, stage_advance_record=self._record(outcome="refused")
        )
        self.assertIs(out, receipt)
        self.assertEqual(json.dumps(out, sort_keys=True), golden)
        # SD-119: the chain-advance path exists but a join with no
        # sub-session chain metadata is a no-op -- this receipt never carries
        # a chain key, byte-identical to pre-SD-119.
        import dispatch_subsession_advance as subsession_advance
        from types import SimpleNamespace

        no_chain = subsession_advance.coordinate_chain_advance_from_joined_rows(
            Path("/nonexistent/jobs.registry"), "att-parent", {
                "att-child": SimpleNamespace(
                    attempt_id="att-child", status="done", metadata={},
                )
            },
        )
        self.assertIsNone(no_chain)
        self.assertNotIn("chain_id", golden)

    def test_no_negotiated_kwarg_exists(self):
        """T1 correction: `receipt_with_stage_advance` used to accept an
        independent `negotiated` bool that could disagree with the record's
        own `outcome` (13.32.1-(3)B's forbidden state -- advanced outcome,
        un-negotiated delivery). Asserting the parameter is entirely gone
        (not merely defaulted) is what makes that combination
        unrepresentable rather than "not currently produced": a future call
        site cannot resurrect the second knob by accident."""

        import inspect  # noqa: PLC0415

        params = inspect.signature(JOIN.receipt_with_stage_advance).parameters
        self.assertNotIn("negotiated", params)

    def test_a19_every_refusal_reason_is_byte_identical(self):
        import dispatch_stage_advance as SA  # noqa: PLC0415

        receipt = {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": "att-parent",
            "children": [],
        }
        golden = json.dumps(receipt, sort_keys=True)
        self.assertEqual(len(SA.REFUSAL_REASONS), 16)
        for reason in SA.REFUSAL_REASONS:
            with self.subTest(reason=reason):
                out = JOIN.receipt_with_stage_advance(
                    receipt,
                    stage_advance_record=self._record(
                        outcome="refused", reason=reason
                    ),
                )
                self.assertIs(out, receipt)
                self.assertEqual(json.dumps(out, sort_keys=True), golden)

    def test_advanced_outcome_attaches_v3_block(self):
        receipt = {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": "att-parent",
            "children": [],
        }
        record = self._record(outcome="advanced")
        out = JOIN.receipt_with_stage_advance(receipt, stage_advance_record=record)
        self.assertIsNot(out, receipt)
        self.assertEqual(out["schema_version"], JOIN.STAGE_ADVANCE_SCHEMA_VERSION)
        self.assertEqual(out["state"], receipt["state"])
        self.assertEqual(out["parent_attempt_id"], receipt["parent_attempt_id"])
        self.assertEqual(
            out[JOIN.STAGE_ADVANCE_RECEIPT_KEY],
            JOIN.stage_advance_receipt_block(record),
        )

    def test_typed_stage_advance_block_strict_decode(self):
        record = self._record(outcome="advanced")
        block = JOIN.stage_advance_receipt_block(record)
        self.assertEqual(JOIN.typed_stage_advance_block(block), block)
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.typed_stage_advance_block({**block, "outcome": "bogus"})
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.typed_stage_advance_block({**block, "registered": "true"})
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.typed_stage_advance_block(
                {k: v for k, v in block.items() if k != "reason"}
            )
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.typed_stage_advance_block({**block, "schema_version": 2})
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.typed_stage_advance_block("not-a-dict")


class CanonicalReceiptAndSealTest(unittest.TestCase):
    """SD-111 P0: canonical digest selection and receipt-body sealing (D-2/C-2)."""

    def _receipt(self, **overrides):
        base = {
            "schema_version": 2,
            "state": "delivered",
            "parent_attempt_id": "att-0000000000000000000000000000aaaa",
            "job_registry": "/tmp/sd111p0/jobs.log",
            "children": [
                {
                    "attempt_id": "att-0000000000000000000000000000bbbb",
                    "status": "done",
                    "readiness": "ready",
                    "reason": "terminal-failure-or-unclosed",
                    "required_action": "inspect-done-failure",
                    "harness": "claude",
                    "delivery_classification": "attention",
                }
            ],
            "delivery_classification": "attention",
        }
        base.update(overrides)
        return base

    def test_a_two_carrier_context_renders_are_byte_identical(self):
        # No render actually depends on process-local state once
        # delivery_timing is excluded; two independent computations over the
        # same logical receipt must agree exactly (probe 2 reproduction).
        receipt = self._receipt()
        first = JOIN.canonical_receipt_digest(receipt)
        second = JOIN.canonical_receipt_digest(json.loads(json.dumps(receipt)))
        self.assertEqual(first, second)

    def test_b_digest_unaffected_by_one_sided_timing_stamp(self):
        receipt = self._receipt()
        untouched = JOIN.canonical_receipt_digest(receipt)
        stamped = JOIN.stamp_delivery_receipt(receipt, "join_completed_ns", at_ns=123)
        self.assertIn("delivery_timing", stamped)
        self.assertNotIn("delivery_timing", receipt)
        self.assertEqual(untouched, JOIN.canonical_receipt_digest(stamped))

    def test_c_armed_and_out_of_vocabulary_keys_never_reach_the_canonical_body(self):
        receipt = self._receipt(
            armed="registry",
            launch_home="/home/example",
            harvest_command="python3 utilities/dispatch-registry.py --harvest",
        )
        canonical = JOIN.canonical_delivery_receipt(receipt)
        self.assertNotIn("armed", canonical)
        self.assertNotIn("launch_home", canonical)
        self.assertNotIn("harvest_command", canonical)
        optional_keys = {"replacement_lineage", "replacement_attention"}
        self.assertEqual(set(canonical), JOIN.CANONICAL_RECEIPT_KEYS - optional_keys)
        self.assertEqual(canonical, self._receipt())
        body = json.dumps(canonical, separators=(",", ":"), sort_keys=True)
        self.assertNotIn("armed=", body)
        # Optional runtime proof belongs to receipt identity only when supplied;
        # it must not inject empty fields into pre-replacement receipts.
        optional = {
            "replacement_lineage": [{"original_attempt_id": "att-original",
                "replacement_attempt_id": "att-replacement", "family_id": "a" * 64,
                "claim_digest": "b" * 64}],
            "replacement_attention": [{"source_attempt_id": "att-replacement",
                "state": "needs-attention", "node": "execute",
                "reason": "automatic-replacement-exhausted"}],
        }
        for key, value in optional.items():
            with self.subTest(optional_key=key):
                projected = JOIN.canonical_delivery_receipt(dict(receipt, **{key: value}))
                self.assertEqual(projected, dict(self._receipt(), **{key: value}))
                self.assertNotEqual(JOIN.canonical_receipt_digest(projected),
                                    JOIN.canonical_receipt_digest(canonical))
                self.assertEqual(JOIN.unseal_delivery_receipt(JOIN.seal_delivery_receipt(projected)), projected)

    def test_d_seal_unseal_round_trips_the_worst_case_2048_byte_body(self):
        # Build a receipt whose canonical JSON encoding is exactly
        # MAX_DELIVERY_RECEIPT_BYTES (2048) UTF-8 bytes -- SD-108's own limit
        # -- by padding one child's `reason` (an ALLOWED_REASONS-typed field
        # in production, but seal/unseal never validates receipt semantics,
        # only bytes) with filler up to the exact byte target.
        receipt = self._receipt()
        encoded_without_filler = json.dumps(
            receipt, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        filler_len = JOIN.MAX_DELIVERY_RECEIPT_BYTES - len(encoded_without_filler)
        self.assertGreater(filler_len, 0)
        receipt["job_registry"] = receipt["job_registry"] + ("x" * filler_len)
        body_bytes = json.dumps(receipt, separators=(",", ":"), sort_keys=True).encode("utf-8")
        self.assertEqual(len(body_bytes), JOIN.MAX_DELIVERY_RECEIPT_BYTES)

        sealed = JOIN.seal_delivery_receipt(receipt)
        self.assertNotIn("=", sealed)
        self.assertNotIn("(", sealed)
        self.assertNotIn(",", sealed)
        self.assertFalse(any(c.isspace() for c in sealed))

        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            digest = JOIN.canonical_receipt_digest(receipt)
            pipe = ",".join([
                "attempt_id=att-0000000000000000000000000000aaaa",
                "delivery_intent=1",
                f"delivery_receipt_digest={digest}",
                f"delivery_receipt_b64={sealed}",
                "note=completed-marker",
            ])
            line = "\t".join(["done", "done", "/repo", "/wt", "slug", pipe])
            jobs.write_text(line + "\n", encoding="utf-8")

            reread = jobs.read_text(encoding="utf-8").splitlines()
            fields = reread[0].split("\t")
            metadata = D.parse_registry_metadata(fields[5])
            self.assertEqual(metadata["delivery_receipt_b64"], sealed)

            restored = JOIN.unseal_delivery_receipt(metadata["delivery_receipt_b64"])
            self.assertEqual(restored, receipt)
            self.assertEqual(JOIN.canonical_receipt_digest(restored), digest)

        tools_dir = str(HERE.parent / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from fleet.collectors import dispatch as fleet_dispatch  # noqa: E402

        fleet_meta = fleet_dispatch._parse_pipe_meta(pipe)
        self.assertEqual(fleet_meta.get("delivery_receipt_b64"), sealed)
        self.assertEqual(fleet_meta.get("delivery_receipt_digest"), digest)
        self.assertEqual(fleet_meta.get("delivery_intent"), "1")

    def test_oversized_receipt_body_is_refused_before_sealing(self):
        receipt = self._receipt(job_registry="x" * JOIN.MAX_DELIVERY_RECEIPT_BYTES)
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.seal_delivery_receipt(receipt)

    def test_unseal_rejects_malformed_input(self):
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.unseal_delivery_receipt("")
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.unseal_delivery_receipt("not base64!!")
        with self.assertRaises(JOIN.JoinContractError):
            JOIN.unseal_delivery_receipt(base64.standard_b64encode(b"[1,2]").decode("ascii"))


class NextLegReceiptTest(unittest.TestCase):
    """The approved route plan's next leg rides a completed owner's child: information only."""

    NEXT_LEG = {"index": 1, "leg": {"capability": "autopilot-code", "shape": "direct"},
                "compose_command": "python3 capability-route.py compose --route-plan rec.json#1"}
    OLD_CHILD_KEYS = frozenset({"attempt_id", "status", "readiness", "reason", "required_action", "harness",
                                "delivery_classification"})

    def test_apply_followup_is_informational_and_does_not_change_receipt_identity(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        jobs = Path(tmp.name) / "jobs.log"
        jobs.write_text(row("done", "owner", "parent", "task", process_metadata={
            "dispatch_depth": "1", "worker_type": "owner", "workflow_completion": "runtime-v1"}))
        followup = {"targets": [{"path": "logo.svg"}], "unrequested": ["icon.svg"],
                    "display": "command --apply logo.svg"}
        receipt = {"children": [{"attempt_id": "owner", "required_action": "advance-completed", "apply_followup": followup}]}
        text = JOIN.completion_followup_text(receipt, jobs=str(jobs))
        self.assertIn("command --apply logo.svg", text)
        self.assertIn("icon.svg", text)
        self.assertIn("Nothing starts it from receipt alone", text)
        self.assertNotIn("--apply icon.svg", text)
        plain = self._receipt()
        with_info = self._receipt(apply_followup=followup)
        self.assertEqual(JOIN.canonical_receipt_digest(plain), JOIN.canonical_receipt_digest(with_info))

    def test_a_session_on_another_server_reads_no_command_of_this_registry(self):
        summary = ("Finished: move it\nResult: PASS. Checked twice\nTo fix something: /usr/bin/python3.11 /home/u/.local/share/h/utilities/"
                   "capability-route.py correct --attempt-id att-1 --message-file <file>\nRecord: /nas/report.md")
        done = {"children": [{"attempt_id": "owner", "required_action": "advance-completed", "next_leg": self.NEXT_LEG}]}
        with mock.patch.object(JOIN, "_failure_lines", return_value=([], False)), \
                mock.patch.object(JOIN, "_completion_work_followup",
                                  return_value=JOIN.runtime_v1_followup_prefix(True, "en") + "\n" + summary + "\nNext: "
                                  + self.NEXT_LEG["compose_command"]):
            text = JOIN.moved_followup_text(done, jobs="/x/jobs.log", lang="en")
        self.assertEqual(text.splitlines()[1:], ["Finished: move it", "Result: PASS. Checked twice", "Record: /nas/report.md",
                                                 "Next: " + self.NEXT_LEG["compose_command"]])
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        jobs = Path(tmp.name) / "jobs.log"
        jobs.write_text(row("done", "owner", "parent", "task", process_metadata={"dispatch_depth": "1", "worker_type": "owner"}))
        failed = {"children": [{"attempt_id": "owner", "required_action": "inspect-done-failure"}]}
        self.assertIn("utilities/", JOIN.completion_followup_text(failed, jobs=str(jobs)))
        with mock.patch.object(JOIN, "_own_end", return_value={"verdict": "BLOCKED", "blocker": "which of the two?", "artifact": "/nas/report.md"}):
            self.assertEqual(JOIN.moved_followup_text(failed, jobs=str(jobs)),
                             "owner - Verdict: BLOCKED. Blocker: which of the two?. Report: /nas/report.md")

    def _receipt(self, **child_extra):
        child = {"attempt_id": "att-0000000000000000000000000000bbbb", "status": "done", "readiness": "ready",
                 "reason": "registry-closed", "required_action": "advance-completed", "harness": "claude",
                 "delivery_classification": "success", **child_extra}
        return {"schema_version": 2, "state": "delivered", "parent_attempt_id": "att-0000000000000000000000000000aaaa",
                "job_registry": "/tmp/x/jobs.log", "children": [child], "delivery_classification": "success"}

    def test_a_receipt_without_the_field_keeps_exactly_its_old_identity(self):
        receipt = self._receipt()
        old_body = {k: v for k, v in receipt.items()}
        old_body["children"] = [{k: v for k, v in c.items() if k in self.OLD_CHILD_KEYS} for c in receipt["children"]]
        reference = hashlib.sha256(json.dumps(old_body, ensure_ascii=True, separators=(",", ":"),
                                              sort_keys=True).encode()).hexdigest()
        self.assertEqual(JOIN.canonical_receipt_digest(receipt), reference)
        self.assertEqual(JOIN.canonical_delivery_receipt(receipt)["children"], old_body["children"])

    def test_the_field_survives_the_canonical_projection_and_the_seal_and_joins_the_identity(self):
        plain, with_leg = self._receipt(), self._receipt(next_leg=self.NEXT_LEG)
        projected = JOIN.canonical_delivery_receipt(with_leg)
        self.assertEqual(projected["children"][0]["next_leg"], self.NEXT_LEG)
        self.assertEqual(JOIN.unseal_delivery_receipt(JOIN.seal_delivery_receipt(projected)), projected)
        self.assertNotEqual(JOIN.canonical_receipt_digest(with_leg), JOIN.canonical_receipt_digest(plain))
        self.assertEqual(JOIN.canonical_receipt_digest(with_leg),
                         JOIN.canonical_receipt_digest(json.loads(json.dumps(with_leg))))

    def test_the_observability_pass_adds_it_for_a_success_and_drops_it_otherwise(self):
        from types import SimpleNamespace
        jobs = Path("/tmp/next-leg-jobs.log")
        state = lambda: JOIN.CurrentDeliveryState(None, "", "", "", "done", "PASS", True, 0, False, completion_proven=True)
        with mock.patch.object(JOIN, "current_delivery_state", side_effect=lambda *a, **k: state()), \
                mock.patch.object(JOIN, "_completed_next_leg", return_value=dict(self.NEXT_LEG)) as found:
            done = JOIN.receipt_with_delivery_observability(self._receipt(), jobs=jobs)
        self.assertEqual(done["children"][0]["next_leg"], self.NEXT_LEG)
        found.assert_called_once()
        with mock.patch.object(JOIN, "current_delivery_state", side_effect=lambda *a, **k: state()), \
                mock.patch.object(JOIN, "_completed_next_leg", return_value=None):
            stale = JOIN.receipt_with_delivery_observability(self._receipt(next_leg=self.NEXT_LEG), jobs=jobs)
        self.assertNotIn("next_leg", stale["children"][0])
        with mock.patch.object(JOIN, "current_delivery_state", return_value=JOIN.CurrentDeliveryState(None, "", "", "", "done", "FAIL", True, 0, False)), \
                mock.patch.object(JOIN, "_completed_next_leg", side_effect=AssertionError("asked for a failure")):
            failed = JOIN.receipt_with_delivery_observability(self._receipt(next_leg=self.NEXT_LEG), jobs=jobs)
        self.assertNotIn("next_leg", failed["children"][0])

    def test_the_next_leg_of_a_bound_completed_owner_is_read_from_its_route_and_nothing_else(self):
        from route_identity import route_hash, route_id_from_hash
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        route = {"artifact_root": str(base), "route_plan": {"decision": "d.json", "digest": "sha256:" + "0" * 64, "index": 0}}
        route["route_hash"] = route_hash(route)
        route["route_id"] = route_id_from_hash(route["route_hash"])
        path = base / "route.json"
        path.write_text(json.dumps(route))
        jobs = base / "jobs.log"
        jobs.write_text(row("done", "owner", "parent", "task", process_metadata={
            "dispatch_depth": "1", "worker_type": "owner", "route_file": str(path),
            "route_hash": route["route_hash"], "workflow_completion": "runtime-v1"}))
        settled = mock.Mock(state="complete")
        with mock.patch("dispatch_terminal_commit.owner_completion_state", return_value=settled), \
                mock.patch("route_plan.next_leg_for_route", return_value=dict(self.NEXT_LEG)) as found:
            self.assertEqual(JOIN._completed_next_leg(jobs, "owner"), self.NEXT_LEG)
            found.assert_called_once()
            with mock.patch("dispatch_terminal_commit.owner_completion_state", return_value=mock.Mock(state="pending")):
                self.assertIsNone(JOIN._completed_next_leg(jobs, "owner"))
            self.assertIsNone(JOIN._completed_next_leg(jobs, "missing"))
        bare = {k: v for k, v in route.items() if k not in ("route_plan", "route_hash", "route_id")}
        bare["route_hash"] = route_hash(bare)
        bare["route_id"] = route_id_from_hash(bare["route_hash"])
        path.write_text(json.dumps(bare))
        with mock.patch("dispatch_terminal_commit.owner_completion_state", return_value=settled):
            self.assertIsNone(JOIN._completed_next_leg(jobs, "owner"))      # no plan, no key

    def test_approved_next_leg_requires_actual_parent_followthrough(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        jobs = Path(tmp.name) / "jobs.log"
        jobs.write_text(row("done", "owner", "parent", "task", process_metadata={
            "dispatch_depth": "1", "worker_type": "owner", "workflow_completion": "runtime-v1"}))
        receipt = {"children": [{"attempt_id": "owner", "required_action": "advance-completed",
                                 "next_leg": self.NEXT_LEG}]}
        text = JOIN.completion_followup_text(receipt, jobs=str(jobs))
        self.assertIn("Close per §0.5", text)
        self.assertIn(self.NEXT_LEG["compose_command"], text)
        self.assertIn("If this next leg is already approved, execute it in this turn", text)
        self.assertIn("Nothing starts it from receipt alone", text)
        plain = JOIN.completion_followup_text({"children": [{"attempt_id": "owner", "required_action": "advance-completed"}]},
                                              jobs=str(jobs))
        self.assertNotIn("next leg", plain)

    def test_completion_followup_preserves_original_task_and_requested_output(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        jobs = Path(tmp.name) / "jobs.log"
        jobs.write_text(row("done", "owner", "parent", "task", process_metadata={
            "dispatch_depth": "1", "worker_type": "owner",
            "workflow_completion": "runtime-v1"}))
        receipt = {"children": [{"attempt_id": "owner",
                                 "required_action": "advance-completed"}]}
        text = JOIN.completion_followup_text(
            receipt, jobs=str(jobs))
        from dispatch_session_sweep import COMPLETION_DELIVERY_HEADER
        fixed_text = COMPLETION_DELIVERY_HEADER + "\n" + text
        # The receipt names the delivery, says no harvest is owed and points at the close
        # contract; the contract itself lives once in every adapter bootstrap and WORKFLOW
        # §0.5, which the session already holds, instead of on every notice.
        required = ("Act on each required_action", "keep failures, unfinished work and questions",
                    "Owner finished; no harvest.", "Close per §0.5")
        missing = [part for part in required if part not in fixed_text]
        self.assertFalse(missing, f"missing completion-close pointers: {missing}")
        receipt_only = "Receipt received. The queue was consumed and ACKed."
        self.assertFalse(all(part in receipt_only for part in required))
        repo = Path(JOIN.__file__).resolve().parents[1]
        contract = ("For material work, follow §0.5. Give the result in one or two sentences.",
                    "Keep requested output.", "A receipt, queue entry or ACK is not execution")
        for bootstrap in ("adapters/claude/CLAUDE.md", "adapters/codex/AGENTS.md", "adapters/opencode/AGENTS.md"):
            flat = " ".join((repo / bootstrap).read_text(encoding="utf-8").split())
            missing = [part for part in contract if part not in flat]
            self.assertFalse(missing, f"{bootstrap} lacks the close contract: {missing}")
        workflow = (repo / "core/WORKFLOW.md").read_text(encoding="utf-8")
        self.assertIn("first close gives\nthe result in one or two sentences", workflow)

    def test_completion_followup_carries_the_runtime_sealed_summary(self):
        import dispatch_terminal_commit as DTC
        import work_intent
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        route_file = root / "rt-owner.json"
        route_file.write_text(json.dumps({"route_id": "rt-owner", "artifact_root": str(root)}))
        jobs = root / "jobs.log"
        jobs.write_text(row("done", "owner", "parent", "task", process_metadata={
            "dispatch_depth": "1", "worker_type": "owner", "workflow_completion": "runtime-v1",
            "owner_route_file": str(route_file)}))
        receipt = {"children": [{"attempt_id": "owner", "required_action": "advance-completed"}]}
        before = JOIN.completion_followup_text(receipt, jobs=str(jobs))
        slot = DTC.terminal_slot(root, "rt-owner", "owner")
        slot.mkdir(parents=True)
        summary = "[완료 요약] autopilot-code · route rt-owner\n결과: 완료\n산출물: 없음"
        (slot / work_intent.SUMMARY_NAME).write_text(summary + "\n")
        text = JOIN.completion_followup_text(receipt, jobs=str(jobs))
        self.assertEqual(before, "Owner finished; no harvest. Close per §0.5.")
        self.assertNotIn("[완료 요약]", before)
        self.assertTrue(text.startswith("Owner finished; no harvest. Close per §0.5;"))
        self.assertIn("the summary below is agent context: do not reproduce it for the person.", text)
        self.assertNotIn("show the runtime summary below to the person", text)
        self.assertIn("\n" + summary, text)
        self.assertNotIn("\n\n", text)
        self.assertEqual(text, JOIN.completion_followup_text(receipt, jobs=str(jobs)))


    def test_a_notice_line_failure_never_loses_the_sealed_summary(self):
        import dispatch_terminal_commit as DTC
        import work_intent
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        route_file = root / "rt-owner.json"
        route_file.write_text(json.dumps({"route_id": "rt-owner", "artifact_root": str(root)}))
        jobs = root / "jobs.log"
        jobs.write_text(row("done", "owner", "parent", "task", process_metadata={
            "dispatch_depth": "1", "worker_type": "owner", "workflow_completion": "runtime-v1",
            "owner_route_file": str(route_file)}))
        slot = DTC.terminal_slot(root, "rt-owner", "owner")
        slot.mkdir(parents=True)
        summary = "[Completion summary] unit · route rt-owner\nResult: Done"
        (slot / work_intent.SUMMARY_NAME).write_text(summary + "\n")
        receipt = {"children": [{"attempt_id": "owner", "required_action": "advance-completed"}]}
        for error in (OSError("store unreadable"), ValueError("bad row")):
            with self.subTest(type(error).__name__), \
                    mock.patch("unit_continue.notice_lines", side_effect=error):
                text = JOIN.completion_followup_text(receipt, jobs=str(jobs))
            self.assertIn("\n" + summary, text)


class MaterializePendingDeliveryTest(unittest.TestCase):
    """SD-111 P2 round 2 C-1: carrier-independent idempotent materializer.

    The invariant under test: after a delivery-owing terminal transition
    commits, a pending record exists even though no carrier (rewake hook,
    session sweep) ever ran -- this suite never imports or calls one.
    """

    CURRENT_METADATA = (
        "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        "fallback_hop=same-harness-headless"
    )

    def _row(self, attempt="att-materialize-fixture"):
        pipe = ",".join([
            self.CURRENT_METADATA,
            f"attempt_id={attempt}",
            "parent_attempt_id=att-materialize-parent",
            "parent_completion_delivery=claude-parent-runtime",
            "parent_sid=sess-materialize-fixture",
            "route_id=rt-materialize-fixture",
            "route_node=execute",
            "harness=claude",
        ])
        return f"2026-08-28T00:00:00Z\topen\t/r\t/w\texecute\t{pipe}"

    def _close_and_get_fields(self, jobs, attempt="att-materialize-fixture"):
        self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-marker"))
        line = jobs.read_text(encoding="utf-8").splitlines()[0]
        return line.split("\t")

    def test_materialize_creates_record_from_intent_stamped_row(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            fields = self._close_and_get_fields(jobs)
            path = JOIN.materialize_pending_delivery(jobs, fields)
            self.assertIsNotNone(path)
            self.assertTrue(path.is_file())
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "pending")
            self.assertEqual(record["attempts"], 0)
            self.assertEqual(record["recipient_kind"], "claude-parent-runtime")
            self.assertEqual(record["attempt_ids"], ["att-materialize-fixture"])
            self.assertEqual(
                record["receipt"]["children"][0]["attempt_id"], "att-materialize-fixture"
            )

    OWNER_METADATA = (
        "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        "fallback_hop=same-harness-headless,worker_type=owner,unit=_kernel/owner"
    )

    def _owner_row(self, attempt="att-materialize-owner"):
        # Real dispatch-depth-1 owner shape (2026-08-29 mega-audit-af row):
        # bound through owner_route_id, no route_id/route_node, no parent attempt.
        pipe = ",".join([
            self.OWNER_METADATA,
            f"attempt_id={attempt}",
            "parent_attempt_id=-",
            "parent_completion_delivery=claude-parent-runtime",
            "parent_sid=sess-materialize-owner",
            "owner_route_id=rt-materialize-owner",
            "owner_route_hash=sha256:owner",
            "harness=claude",
        ])
        return f"2026-08-28T00:00:00Z\topen\t/r\t/w\towner-slug\t{pipe}"

    def test_materialize_owner_row_resolves_identity_from_owner_route(self):
        # Regression: before 2026-08-29 every owner terminal was refused as
        # identity-incomplete (route_id/route_node empty) and the depth-0
        # session never received a pending record.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._owner_row() + "\n", encoding="utf-8")
            fields = self._close_and_get_fields(jobs, "att-materialize-owner")
            self.assertEqual(
                JOIN.pending_record_identity(D.parse_registry_metadata(fields[5])),
                ("rt-materialize-owner", JOIN.OWNER_ROUTE_NODE, JOIN.NO_PARENT_ATTEMPT),
            )
            path = JOIN.materialize_pending_delivery(jobs, fields)
            self.assertIsNotNone(path)
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(record["route_id"], "rt-materialize-owner")
            self.assertEqual(record["route_node"], "_owner")
            self.assertEqual(record["parent_attempt_id"], "-")
            self.assertEqual(record["recipient_kind"], "claude-parent-runtime")
            self.assertEqual(record["state"], "pending")

    FRAME_METADATA = (
        "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        "fallback_hop=same-harness-headless,worker_type=frame"
    )

    def _frame_row(self, attempt="att-materialize-frame"):
        # Real dispatch-depth-1 frame shape (2026-09-17 rt-4a5f4051 row):
        # route_id/route_node like a stage row, launched by the depth-0
        # session, so no parent attempt key at all.
        pipe = ",".join([
            self.FRAME_METADATA,
            f"attempt_id={attempt}",
            "parent_completion_delivery=claude-parent-runtime",
            "parent_sid=sess-materialize-frame",
            "route_id=rt-materialize-frame",
            "route_node=frame",
            "harness=claude",
        ])
        return f"2026-09-17T00:00:00Z\topen\t/r\t/w\tframe-slug\t{pipe}"

    def test_materialize_frame_row_resolves_no_parent_sentinel(self):
        # Regression (2026-09-17): a depth-1 frame terminal was refused as
        # identity-incomplete (empty parent attempt), no pending record was
        # ever created, and the asyncRewake carrier exited 0 -- the depth-0
        # session never woke for a finished frame.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._frame_row() + "\n", encoding="utf-8")
            fields = self._close_and_get_fields(jobs, "att-materialize-frame")
            self.assertEqual(
                JOIN.pending_record_identity(D.parse_registry_metadata(fields[5])),
                ("rt-materialize-frame", "frame", JOIN.NO_PARENT_ATTEMPT),
            )
            path = JOIN.materialize_pending_delivery(jobs, fields)
            self.assertIsNotNone(path)
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(record["route_id"], "rt-materialize-frame")
            self.assertEqual(record["route_node"], "frame")
            self.assertEqual(record["parent_attempt_id"], "-")
            self.assertEqual(record["recipient_kind"], "claude-parent-runtime")
            self.assertEqual(record["state"], "pending")

    def test_frame_row_without_route_identity_stays_incomplete(self):
        # A frame row that lost its route_id/route_node must not be minted an
        # identity out of thin air.
        metadata = D.parse_registry_metadata(",".join([
            self.FRAME_METADATA, "attempt_id=att-frame-bare",
            "parent_sid=sess-x", "parent_completion_delivery=claude-parent-runtime",
        ]))
        self.assertEqual(JOIN.pending_record_identity(metadata)[2], "")

    def test_stage_row_identity_is_unchanged_by_owner_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            fields = self._close_and_get_fields(jobs)
            self.assertEqual(
                JOIN.pending_record_identity(D.parse_registry_metadata(fields[5])),
                ("rt-materialize-fixture", "execute", "att-materialize-parent"),
            )

    def test_standalone_stage_terminal_materializes_for_each_harness_and_parent(self):
        # 2026-10-08: the raw first-NOW verification stage had no owner route.
        # A terminal intent alone left no ledger for the parent courier.
        for harness in ("claude", "codex", "opencode"):
            for delivery in ("claude-parent-runtime", "codex-native-queue"):
                with self.subTest(harness=harness, delivery=delivery), \
                        tempfile.TemporaryDirectory() as td:
                    jobs = Path(td) / "jobs.log"
                    attempt = f"att-standalone-{harness}"
                    pipe = ",".join([
                        self.CURRENT_METADATA.replace("dispatch_depth=2", "dispatch_depth=1"),
                        f"attempt_id={attempt}", "worker_type=stage", "unit=qa/test",
                        f"parent_completion_delivery={delivery}",
                        "parent_sid=sess-standalone", f"harness={harness}",
                    ])
                    jobs.write_text(f"t\topen\t/r\t/w\tfirst-now\t{pipe}\n")
                    self.assertTrue(D.close_attempt_row(jobs, attempt, "dead-exact-pid"))
                    registry_before = jobs.read_bytes()
                    path = JOIN.materialize_after_terminal_close(jobs, attempt)
                    self.assertIsNotNone(path)
                    record = json.loads(path.read_text())
                    self.assertEqual(record["route_id"], f"stage:{attempt}")
                    self.assertEqual(record["route_node"], "_stage")
                    self.assertEqual(record["parent_attempt_id"], JOIN.NO_PARENT_ATTEMPT)
                    self.assertEqual(record["recipient_kind"], delivery)
                    self.assertEqual(record["attempt_ids"], [attempt])
                    self.assertEqual(record["state"], "pending")
                    self.assertEqual(record["receipt"]["delivery_classification"], "attention")
                    # Existing trigger/backstop replay is idempotent and grants
                    # neither a route binding nor a different terminal result.
                    self.assertEqual(JOIN.materialize_after_terminal_close(jobs, attempt), path)
                    self.assertEqual(jobs.read_bytes(), registry_before)
                    self.assertEqual(len(list(path.parent.glob("delivery-*.json"))), 1)

    def test_standalone_stage_scope_does_not_cover_incomplete_bound_stage(self):
        metadata = D.parse_registry_metadata(",".join([
            self.CURRENT_METADATA.replace("dispatch_depth=2", "dispatch_depth=1"),
            "attempt_id=att-partial-stage", "worker_type=stage",
            "route_id=rt-partial", "parent_sid=sess-standalone",
        ]))
        self.assertEqual(JOIN.pending_record_identity(metadata), ("rt-partial", "", ""))
        metadata.pop("route_id")
        metadata["dispatch_depth"] = "2"
        self.assertEqual(JOIN.pending_record_identity(metadata), ("", "", ""))
        metadata["dispatch_depth"] = "1"
        metadata.pop("attempt_id")
        self.assertEqual(JOIN.pending_record_identity(metadata)[0], "")

    def test_refused_materialize_leaves_a_durable_log_line(self):
        # A depth-2 row with no route identity is still refused, but the
        # refusal must now be traceable after the fact.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            pipe = ",".join([
                self.CURRENT_METADATA,
                "attempt_id=att-materialize-broken",
                "parent_attempt_id=att-materialize-parent",
                "parent_completion_delivery=claude-parent-runtime",
                "parent_sid=sess-materialize-fixture",
                "harness=claude",
            ])
            jobs.write_text(
                f"2026-08-28T00:00:00Z\topen\t/r\t/w\texecute\t{pipe}\n", encoding="utf-8"
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-materialize-broken", "completed-marker"))
            self.assertIsNone(JOIN.materialize_after_terminal_close(jobs, "att-materialize-broken"))
            log = Path(td) / "logs" / JOIN.PENDING_DELIVERY_LOG
            self.assertTrue(log.is_file())
            entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(entry["event"], "delivery-persistence-refused")
            self.assertEqual(entry["attempt_id"], "att-materialize-broken")
            self.assertIn("identity-incomplete", entry["reason"])

    def test_materialize_returns_none_without_delivery_intent(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            pipe = f"{self.CURRENT_METADATA},attempt_id=att-no-recipient"
            jobs.write_text(
                f"2026-08-28T00:00:00Z\topen\t/r\t/w\texecute\t{pipe}\n", encoding="utf-8"
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-no-recipient", "completed-marker"))
            fields = jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")
            self.assertIsNone(JOIN.materialize_pending_delivery(jobs, fields))

    def test_trigger_1_then_trigger_2_converge_on_one_record(self):
        # Trigger 1 (in-process, right after lock release) and trigger 2
        # (reconcile backstop) both call this same function; N calls for one
        # row must produce exactly one file (round 2 C-1).
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            fields = self._close_and_get_fields(jobs)
            first_path = JOIN.materialize_pending_delivery(jobs, fields)
            second_path = JOIN.materialize_pending_delivery(jobs, fields)
            self.assertEqual(first_path, second_path)
            directory = first_path.parent
            self.assertEqual(len(list(directory.glob("*.json"))), 1)

    def test_a_waiting_carrier_makes_the_record_a_skipped_first_call_never_made(self):
        # The close's first call did not run (the launcher died right after
        # releasing the lock). The carrier waiting for that execution makes the
        # record through `ensure_completion_record`.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            self._close_and_get_fields(jobs)
            root = jobs.resolve(strict=False).parent
            self.assertEqual(list((root / "pending-delivery").glob("*/*.json")), [])
            made = JOIN.ensure_completion_record(jobs, "att-materialize-fixture", {}, now=0.0)
            self.assertIsNotNone(made.path)
            self.assertTrue(made.path.is_file())
            self.assertEqual(len(list((root / "pending-delivery").glob("*/*.json"))), 1)

    def test_a_record_a_carrier_made_is_unclaimed_and_unsent_until_a_carrier_claims_it(self):
        # §4.4's invariant, kept: making the record claims, emits and acks nothing. This
        # test imports neither hooks/dispatch-owner-rewake.py nor dispatch_session_sweep.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            self._close_and_get_fields(jobs)
            made = JOIN.ensure_completion_record(jobs, "att-materialize-fixture", {}, now=0.0)
            record = json.loads(made.path.read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "pending")
            self.assertIsNone(record["claim_owner"])
            self.assertIsNone(record["claimed_at_ns"])
            self.assertEqual(record["attempts"], 0)

    def test_identity_conflict_receipt_digest_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            fields = self._close_and_get_fields(jobs)
            metadata = D.parse_registry_metadata(fields[5])
            corrupted = dict(metadata)
            corrupted["delivery_receipt_digest"] = "0" * 64
            pipe = ",".join(f"{k}={v}" for k, v in corrupted.items())
            fields[5] = pipe
            import dispatch_pending_delivery as PD  # noqa: E402
            with self.assertRaises(PD.PendingDeliveryError) as ctx:
                JOIN.materialize_pending_delivery(jobs, fields)
            self.assertEqual(ctx.exception.reason, "pending-delivery-identity-conflict")

    def _owner_row_variant(
        self, attempt, *, worker_type, dispatch_depth, owner_route_id="rt-a47-3-owner"
    ):
        # A47-3: exercise the `worker_type=owner OR dispatch_depth=1` gate as
        # an OR, not an AND -- one field set, the other left off its owner
        # value, still must resolve through owner_route_id.
        fields = [
            f"attempt_schema_version=2,dispatch_depth={dispatch_depth},"
            "transport=headless,execution_surface=registered-headless,"
            f"registered_worker=1,fallback_hop=same-harness-headless,"
            f"worker_type={worker_type},unit=_kernel/owner",
            f"attempt_id={attempt}",
            "parent_attempt_id=-",
            "parent_completion_delivery=claude-parent-runtime",
            f"parent_sid=sess-{attempt}",
            "harness=claude",
        ]
        if owner_route_id:
            fields.insert(-1, f"owner_route_id={owner_route_id}")
            fields.insert(-1, "owner_route_hash=sha256:owner")
        pipe = ",".join(fields)
        return f"2026-08-28T00:00:00Z\topen\t/r\t/w\towner-slug\t{pipe}"

    def test_a47_3_owner_row_identity_sentinels(self):
        # Predicate: for every terminal row with worker_type=owner OR
        # dispatch_depth=1, record.route_id == row.owner_route_id,
        # record.route_node == "_owner", record.parent_attempt_id == "-" --
        # and a plain dispatch-depth-2 stage row's identity is untouched.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"

            # (a) worker_type=owner alone (dispatch_depth left at 2).
            attempt_a = "att-a47-3-workertype-owner"
            jobs.write_text(
                self._owner_row_variant(
                    attempt_a,
                    worker_type="owner",
                    dispatch_depth="2",
                    owner_route_id="rt-a47-3-owner-a",
                )
                + "\n",
                encoding="utf-8",
            )
            fields_a = self._close_and_get_fields(jobs, attempt_a)
            metadata_a = D.parse_registry_metadata(fields_a[5])
            self.assertEqual(
                JOIN.pending_record_identity(metadata_a),
                ("rt-a47-3-owner-a", JOIN.OWNER_ROUTE_NODE, JOIN.NO_PARENT_ATTEMPT),
            )
            record_a = json.loads(
                JOIN.materialize_pending_delivery(jobs, fields_a).read_text(encoding="utf-8")
            )
            self.assertEqual(record_a["route_id"], "rt-a47-3-owner-a")
            self.assertEqual(record_a["route_node"], JOIN.OWNER_ROUTE_NODE)
            self.assertEqual(record_a["parent_attempt_id"], JOIN.NO_PARENT_ATTEMPT)

            # (b) dispatch_depth=1 alone (worker_type left off "owner").
            attempt_b = "att-a47-3-depth-one"
            jobs.write_text(
                self._owner_row_variant(
                    attempt_b,
                    worker_type="quick",
                    dispatch_depth="1",
                    owner_route_id="rt-a47-3-owner-b",
                )
                + "\n",
                encoding="utf-8",
            )
            fields_b = self._close_and_get_fields(jobs, attempt_b)
            metadata_b = D.parse_registry_metadata(fields_b[5])
            self.assertEqual(
                JOIN.pending_record_identity(metadata_b),
                ("rt-a47-3-owner-b", JOIN.OWNER_ROUTE_NODE, JOIN.NO_PARENT_ATTEMPT),
            )
            record_b = json.loads(
                JOIN.materialize_pending_delivery(jobs, fields_b).read_text(encoding="utf-8")
            )
            self.assertEqual(record_b["route_id"], "rt-a47-3-owner-b")
            self.assertEqual(record_b["route_node"], JOIN.OWNER_ROUTE_NODE)
            self.assertEqual(record_b["parent_attempt_id"], JOIN.NO_PARENT_ATTEMPT)

            # (c) an ordinary stage row's identity is unchanged by any of the
            # owner resolution above.
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            stage_fields = self._close_and_get_fields(jobs)
            stage_metadata = D.parse_registry_metadata(stage_fields[5])
            self.assertEqual(
                JOIN.pending_record_identity(stage_metadata),
                ("rt-materialize-fixture", "execute", "att-materialize-parent"),
            )

    def test_a47_3_missing_owner_route_id_refused(self):
        # Predicate: an owner-identified row with no owner_route_id resolves
        # to route_id="", so `create()`'s identity check refuses it -- zero
        # records, one typed identity-incomplete refusal.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            attempt = "att-a47-3-missing-owner-route"
            jobs.write_text(
                self._owner_row_variant(
                    attempt, worker_type="owner", dispatch_depth="1", owner_route_id=None
                )
                + "\n",
                encoding="utf-8",
            )
            fields = self._close_and_get_fields(jobs, attempt)
            metadata = D.parse_registry_metadata(fields[5])
            self.assertEqual(
                JOIN.pending_record_identity(metadata),
                ("", JOIN.OWNER_ROUTE_NODE, JOIN.NO_PARENT_ATTEMPT),
            )
            import dispatch_pending_delivery as PD  # noqa: E402

            with self.assertRaises(PD.PendingDeliveryError) as ctx:
                JOIN.materialize_pending_delivery(jobs, fields)
            self.assertEqual(ctx.exception.reason, "pending-delivery-identity-conflict")
            self.assertEqual(ctx.exception.detail, "identity-incomplete")

            self.assertIsNone(JOIN.materialize_after_terminal_close(jobs, attempt))
            record_dir = Path(td) / "pending-delivery"
            records = list(record_dir.rglob("*.json")) if record_dir.is_dir() else []
            self.assertEqual(len(records), 0)
            log = Path(td) / "logs" / JOIN.PENDING_DELIVERY_LOG
            entries = [
                json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
            ]
            refusals = [e for e in entries if e["attempt_id"] == attempt]
            self.assertEqual(len(refusals), 1)
            self.assertIn("identity-incomplete", refusals[0]["reason"])

    def test_owner_row_identity_resolves_verified_advance_over_sealed_route_id(self):
        # An owner may have advanced past its launch-sealed owner_route_id;
        # when a jobs path is supplied the verified current binding must win.
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location(
            "owner_route_binding_ocj", HERE / "owner_route_binding.py"
        )
        orb = _ilu.module_from_spec(spec)
        sys.modules[spec.name] = orb
        spec.loader.exec_module(orb)
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            metadata = {
                "worker_type": "owner", "dispatch_depth": "1",
                "attempt_id": "att-advance-owner",
                "owner_route_file": str(Path(td) / "r0.json"),
                "owner_route_id": "rt-sealed-r0",
                "owner_route_hash": "sha256:r0",
            }
            current = orb.OwnerRouteBinding(str(Path(td) / "r1.json"), "rt-current-r1", "sha256:r1")
            with mock.patch.object(orb, "resolve_owner_route_lifecycle",
                                   return_value=(current, "owner-route-advance-current")), \
                 mock.patch.dict(sys.modules, {"owner_route_binding": orb}):
                result = JOIN.pending_record_identity(metadata, jobs)
            self.assertEqual(result, ("rt-current-r1", JOIN.OWNER_ROUTE_NODE, JOIN.NO_PARENT_ATTEMPT))

    def test_owner_row_identity_preserves_sealed_route_id_when_advance_absent(self):
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location(
            "owner_route_binding_ocj2", HERE / "owner_route_binding.py"
        )
        orb = _ilu.module_from_spec(spec)
        sys.modules[spec.name] = orb
        spec.loader.exec_module(orb)
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            metadata = {
                "worker_type": "owner", "dispatch_depth": "1",
                "attempt_id": "att-legacy-owner",
                "owner_route_file": str(Path(td) / "r0.json"),
                "owner_route_id": "rt-sealed-r0",
                "owner_route_hash": "sha256:r0",
            }
            anchor = orb.OwnerRouteBinding(str(Path(td) / "r0.json"), "rt-sealed-r0", "sha256:r0")
            with mock.patch.object(orb, "resolve_owner_route_lifecycle",
                                   return_value=(anchor, "owner-route-launch-binding")), \
                 mock.patch.dict(sys.modules, {"owner_route_binding": orb}):
                result = JOIN.pending_record_identity(metadata, jobs)
            self.assertEqual(result, ("rt-sealed-r0", JOIN.OWNER_ROUTE_NODE, JOIN.NO_PARENT_ATTEMPT))

    def test_owner_row_identity_resolves_post_launch_attachment_without_sealed_tuple(self):
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location(
            "owner_route_binding_ocj_attach", HERE / "owner_route_binding.py"
        )
        orb = _ilu.module_from_spec(spec)
        sys.modules[spec.name] = orb
        spec.loader.exec_module(orb)
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            metadata = {
                "worker_type": "owner", "dispatch_depth": "1",
                "attempt_id": "att-attached-owner",
            }
            current = orb.OwnerRouteBinding(
                str(Path(td) / "r0.json"), "rt-attached-r0", "sha256:r0"
            )
            with mock.patch.object(
                orb, "resolve_owner_route_lifecycle",
                return_value=(current, "owner-route-post-launch-attachment"),
            ), mock.patch.dict(sys.modules, {"owner_route_binding": orb}):
                result = JOIN.pending_record_identity(metadata, jobs)
            self.assertEqual(
                result, ("rt-attached-r0", JOIN.OWNER_ROUTE_NODE, JOIN.NO_PARENT_ATTEMPT)
            )

    def test_owner_row_identity_refuses_on_invalid_advance_evidence(self):
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location(
            "owner_route_binding_ocj3", HERE / "owner_route_binding.py"
        )
        orb = _ilu.module_from_spec(spec)
        sys.modules[spec.name] = orb
        spec.loader.exec_module(orb)
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            metadata = {
                "worker_type": "owner", "dispatch_depth": "1",
                "attempt_id": "att-tampered-owner",
                "owner_route_file": str(Path(td) / "r0.json"),
                "owner_route_id": "rt-sealed-r0",
                "owner_route_hash": "sha256:r0",
            }
            with mock.patch.object(
                orb, "resolve_owner_route_lifecycle",
                side_effect=orb.OwnerRouteBindingError("owner-route-advance-target-invalid"),
            ), mock.patch.dict(sys.modules, {"owner_route_binding": orb}):
                with self.assertRaisesRegex(JOIN.JoinContractError, "owner-route-advance-conflict"):
                    JOIN.pending_record_identity(metadata, jobs)

    def test_a47_9_persistence_refusal_observed_row_close_unchanged(self):
        # Predicate: forcing N materialize failures produces exactly N
        # observed `delivery-persistence-refused` log entries, and none of
        # them change whether the underlying row-close already succeeded --
        # row status stays "done" (delta 0) regardless of the persistence
        # outcome downstream of it.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            attempts = ["att-a47-9-forced-a", "att-a47-9-forced-b"]
            rows = "\n".join(self._row(attempt) for attempt in attempts) + "\n"
            jobs.write_text(rows, encoding="utf-8")
            for attempt in attempts:
                self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-marker"))

            def _row_status(attempt):
                for line in jobs.read_text(encoding="utf-8").splitlines():
                    fields = line.split("\t")
                    if D.parse_registry_metadata(fields[5]).get("attempt_id") == attempt:
                        return fields[1]
                return None

            pre_status = {attempt: _row_status(attempt) for attempt in attempts}
            self.assertEqual(set(pre_status.values()), {"done"})

            import dispatch_pending_delivery as PD  # noqa: E402

            with mock.patch.object(
                JOIN.pending_delivery,
                "create",
                side_effect=PD.PendingDeliveryError("delivery-persistence-refused", "forced"),
            ):
                results = [
                    JOIN.materialize_after_terminal_close(jobs, attempt)
                    for attempt in attempts
                ]
            self.assertEqual(results, [None, None])

            post_status = {attempt: _row_status(attempt) for attempt in attempts}
            self.assertEqual(pre_status, post_status)

            log = Path(td) / "logs" / JOIN.PENDING_DELIVERY_LOG
            entries = [
                json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
            ]
            forced_refusals = [
                e
                for e in entries
                if e["event"] == "delivery-persistence-refused" and e["attempt_id"] in attempts
            ]
            self.assertEqual(len(forced_refusals), len(attempts))
            for entry in forced_refusals:
                self.assertIn("forced", entry["reason"])


class TerminalReconcileWithMissingSealedTreeTest(unittest.TestCase):
    """SD-115 axis 4 (짝), C47-14: `pending_record_identity`'s lazy
    `from owner_route_binding import (...)` (`dispatch_completion_join.py:239`)
    raises `ModuleNotFoundError` -- a subclass of `ImportError`, not one of
    the exception types `materialize_after_terminal_close`'s except tuple
    caught before this cycle -- when the sealed release tree it lives under
    has already been pruned out from under a still-running process. Before
    the fix that one exception type escaped `materialize_after_terminal_close`
    entirely: no refusal record, no trace anywhere (R6: the fix must not
    silently swallow a *different*, unrelated exception either -- the
    assertions below check the refusal's `reason` actually names
    `ModuleNotFoundError`/the missing module, not just that some refusal
    exists).
    """

    OWNER_METADATA = (
        "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        "fallback_hop=same-harness-headless,worker_type=owner,unit=_kernel/owner"
    )

    def _owner_row(self, attempt="att-missing-sealed-tree"):
        pipe = ",".join([
            self.OWNER_METADATA,
            f"attempt_id={attempt}",
            "parent_attempt_id=-",
            "parent_completion_delivery=claude-parent-runtime",
            "parent_sid=sess-missing-sealed-tree",
            "harness=claude",
        ])
        return f"2026-09-03T00:00:00Z\topen\t/r\t/w\towner-slug\t{pipe}"

    def test_missing_sealed_tree_terminal_reconcile_leaves_a_typed_refusal(self):
        attempt = "att-missing-sealed-tree"
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._owner_row(attempt) + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-marker"))

            # Simulate the sealed release tree `owner_route_binding` lives
            # under having been pruned: the module is simply gone.
            with mock.patch.dict(sys.modules, {"owner_route_binding": None}):
                result = JOIN.materialize_after_terminal_close(jobs, attempt)

            self.assertIsNone(result)
            log = Path(td) / "logs" / JOIN.PENDING_DELIVERY_LOG
            entries = [
                json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
            ]
            refusals = [e for e in entries if e["attempt_id"] == attempt]
            self.assertEqual(len(refusals), 1)
            # The row-close itself never raised (materialize_after_terminal_close
            # returned None, not an exception) -- the escaping type was
            # ModuleNotFoundError specifically, caught only because it is an
            # ImportError subclass; the refusal reason names the missing module.
            self.assertIn("owner_route_binding", refusals[0]["reason"])


class ReconcilePendingDeliveryTest(unittest.TestCase):
    """The expiry actor and retention prune (§2-b-2/§2-c).

    ``reconcile_pending_delivery`` is the bounded-cadence sweep wired into
    `dispatch-registry.py reconcile --apply` -- it is exercised here directly
    against a synthetic ``jobs.log`` + pending-delivery tree, never through a
    live registry.
    """

    CURRENT_METADATA = (
        "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        "fallback_hop=same-harness-headless"
    )

    def _row(self, attempt, *, ancestry=None):
        pipe = ",".join(filter(None, [
            self.CURRENT_METADATA,
            f"attempt_id={attempt}",
            "parent_attempt_id=att-reconcile-parent",
            "parent_completion_delivery=claude-parent-runtime",
            f"parent_sid=sess-{attempt}",
            "route_id=rt-reconcile-fixture",
            "route_node=execute",
            "harness=claude",
            (
                f"parent_runtime_pid={ancestry[0]},parent_runtime_pid_start={ancestry[1]}"
                if ancestry else None
            ),
        ]))
        return f"2026-08-28T00:00:00Z\topen\t/r\t/w\texecute\t{pipe}"

    def _live_parent_notice(self, td):
        """A closed row's notice whose exact parent (this process, same birth)
        is alive, made by the normal close/materialize API, 8 days old."""
        jobs = Path(td) / "jobs.log"
        attempt = "att-reconcile-live-ttl"
        birth = D.process_start_ticks(os.getpid())
        row = self._row(attempt, ancestry=(os.getpid(), birth)).replace(
            "route_node=execute", "route_node=notice")
        jobs.write_text(row + "\n", encoding="utf-8")
        self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-marker"))
        self.assertTrue(JOIN.materialize_after_terminal_close(jobs, attempt))
        pd = JOIN.pending_delivery
        owner = JOIN.current_attempt_row(jobs, attempt)
        sid, delivery = owner.metadata["parent_sid"], owner.metadata["delivery_id"]
        record = pd.read(jobs.parent, sid, delivery)
        self.assertEqual(record["route_node"], "notice")
        old = time.time() - 8 * 86400
        os.utime(pd.record_path(jobs.parent, sid, delivery), (old, old))
        self.assertEqual(JOIN.expire_pending_for_dead_recipient(
            jobs, owner.metadata, record, attempt_id=attempt), "pending")
        # A readable, empty archive as in a live state root: only the registry
        # observation itself stands between this notice and the TTL.
        (jobs.parent / "archive" / "registry-2026-08").mkdir(parents=True)
        (jobs.parent / "archive" / "registry-2026-08" / "rows.jsonl").write_text("")
        return jobs, sid, delivery

    def test_notice_ttl_never_ages_out_a_notice_its_row_still_protects(self):
        # Review R1 (PR #1529): the dead-recipient rule keeps a live parent's
        # notice pending; an 8-day mtime alone must not expire it.
        with tempfile.TemporaryDirectory() as td:
            jobs, sid, delivery = self._live_parent_notice(td)
            result = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(result["expired"], 0)
            self.assertEqual(JOIN.pending_delivery.read(
                jobs.parent, sid, delivery)["state"], "pending")

    def test_notice_ttl_keeps_every_notice_when_the_registry_was_not_observed(self):
        # Reviews R2 and R3 (PR #1529): a registry that could not be read
        # (OSError, a directory), is missing, is a broken symlink, or has an
        # owner row that does not parse (7 fields) was not observed, so the
        # live parent's 8-day notice is kept, never read as "no owner".
        def oserror(jobs):
            def unreadable(*_args, **_kwargs):
                raise OSError("fixture registry read unavailable")
            return mock.patch.dict(JOIN.reconcile_pending_delivery.__globals__,
                                   {"registry_lines": unreadable})

        def directory(jobs):
            jobs.unlink()
            jobs.mkdir()
            return contextlib.nullcontext()

        def missing(jobs):
            jobs.rename(jobs.with_name("jobs.log.fixture-backup"))
            return contextlib.nullcontext()

        def broken_link(jobs):
            jobs.rename(jobs.with_name("jobs.log.fixture-backup"))
            jobs.symlink_to(jobs.with_name("jobs.log.nowhere"))
            return contextlib.nullcontext()

        def seven_fields(jobs):
            lines = jobs.read_text(encoding="utf-8").splitlines()
            jobs.write_text("".join(line + "\textra\n" for line in lines), encoding="utf-8")
            return contextlib.nullcontext()

        for failure in (oserror, directory, missing, broken_link, seven_fields):
            with self.subTest(failure=failure.__name__), tempfile.TemporaryDirectory() as td:
                jobs, sid, delivery = self._live_parent_notice(td)
                with failure(jobs):
                    result = JOIN.reconcile_pending_delivery(jobs)
                self.assertEqual(result["expired"], 0)
                self.assertEqual(JOIN.pending_delivery.read(
                    jobs.parent, sid, delivery)["state"], "pending")

    def test_the_sweep_makes_no_record_for_a_row_whose_close_made_none(self):
        # A missing record is made by the carrier waiting for that execution
        # (`ensure_completion_record`); the periodic sweep only expires and prunes.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row("att-reconcile-a") + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-a", "completed-marker"))
            with mock.patch.object(JOIN, "materialize_after_terminal_close") as materialize:
                result = JOIN.reconcile_pending_delivery(jobs)
            materialize.assert_not_called()
            self.assertNotIn("materialized", result)
            root = jobs.resolve(strict=False).parent
            self.assertEqual(list((root / "pending-delivery").glob("*/*.json")), [])
            made = JOIN.ensure_completion_record(jobs, "att-reconcile-a", {}, now=0.0)
            self.assertIsNotNone(made.path)
            self.assertEqual(len(list((root / "pending-delivery").glob("*/*.json"))), 1)

    def test_a_retired_recipient_kind_is_refused_once_not_every_sweep(self):
        # HOOK-LATENCY 7-4: 59 rows of a retired kind were re-materialized (and
        # jobs.log re-parsed) on every sweep, failing with recipient-kind-unknown.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row("att-reconcile-retired") + "\n", encoding="utf-8")
            with mock.patch.object(JOIN, "materialize_pending_delivery"):
                self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-retired", "completed-marker"))
            jobs.write_text(jobs.read_text(encoding="utf-8").replace(
                "claude-parent-runtime", "parent-runtime-supervised"), encoding="utf-8")
            row = JOIN.current_attempt_row(jobs, "att-reconcile-retired")
            self.assertEqual(row.metadata.get("delivery_recipient_kind"), "parent-runtime-supervised")
            self.assertEqual(JOIN.unpersistable_recipient_kind(row.metadata),
                             "parent-runtime-supervised")
            # The terminal trigger still refuses and records it, without claim work.
            with mock.patch("dispatch_replacement.accept_terminal_delivery_duty") as accept:
                self.assertIsNone(JOIN.materialize_after_terminal_close(jobs, "att-reconcile-retired"))
            accept.assert_not_called()
            real = JOIN.materialize_after_terminal_close
            with mock.patch.object(JOIN, "materialize_after_terminal_close",
                                   side_effect=real) as materialize:
                JOIN.reconcile_pending_delivery(jobs)
                JOIN.reconcile_pending_delivery(jobs)
            materialize.assert_not_called()
            outcome = JOIN.ensure_completion_record(jobs, "att-reconcile-retired", {}, now=0.0)
            self.assertEqual((outcome.path, outcome.reason, outcome.wait),
                             (None, "recipient-kind-unknown", False))

    def test_second_pass_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row("att-reconcile-b") + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-b", "completed-marker"))
            self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, "att-reconcile-b"))
            JOIN.reconcile_pending_delivery(jobs)
            JOIN.reconcile_pending_delivery(jobs)
            root = jobs.resolve(strict=False).parent
            self.assertEqual(len(list((root / "pending-delivery").glob("*/*.json"))), 1)

    def test_expires_a_record_whose_owning_runtime_process_is_provably_dead(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            dead_ancestry = ("999999999", "123456789")
            jobs.write_text(
                self._row("att-reconcile-c", ancestry=dead_ancestry) + "\n", encoding="utf-8"
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-c", "completed-marker"))
            self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, "att-reconcile-c"))
            first = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(first["expired"], 1)
            root = jobs.resolve(strict=False).parent
            record_file = next((root / "pending-delivery").glob("*/*.json"))
            record = json.loads(record_file.read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "expired")
            self.assertEqual(record["expiry_reason"], "recipient-session-gone")
            # Expired records are never deleted (§10.2).
            self.assertTrue(record_file.is_file())

    def test_reconcile_keeps_delivery_for_a_resumed_parent_until_it_exits(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            jobs = Path(td) / "jobs.log"
            attempt = unique_attempt_id("att-reconcile-resumed")
            sid = f"sess-{attempt}"
            with mock.patch.dict(os.environ, {"HOME": str(home),
                                              "CLAUDE_CONFIG_DIR": str(home / ".claude")}):
                original = NativeSession(self, sid=sid, home=home)
                jobs.write_text(self._row(attempt, ancestry=(original.pid, original.birth)) + "\n",
                                encoding="utf-8")
                original.stop()
                resumed = NativeSession(self, sid=sid, home=home)
                try:
                    self.assertNotEqual(resumed.pid, original.pid)
                    self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-marker"))
                    self.assertTrue(JOIN.materialize_after_terminal_close(jobs, attempt))
                    owner = JOIN.current_attempt_row(jobs, attempt)
                    delivery = owner.metadata["delivery_id"]

                    result = JOIN.reconcile_pending_delivery(jobs)
                    record = JOIN.pending_delivery.read(jobs.parent, sid, delivery)
                    self.assertEqual((record["state"], result["expired"]), ("pending", 0))
                finally:
                    resumed.stop()

                result = JOIN.reconcile_pending_delivery(jobs)
                record = JOIN.pending_delivery.read(jobs.parent, sid, delivery)
                self.assertEqual((record["state"], record["expiry_reason"], result["expired"]),
                                 ("expired", "recipient-session-gone", 1))

    def test_reconcile_prunes_terminal_records_past_retention_only(self):
        """SD-111 §(7) v66: the reconcile actor prunes acked/expired records
        older than the retention window and leaves open ones alone."""
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            dead_ancestry = ("999999999", "123456789")
            jobs.write_text(
                self._row("att-reconcile-p", ancestry=dead_ancestry) + "\n", encoding="utf-8"
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-p", "completed-marker"))
            self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, "att-reconcile-p"))
            first = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(first["expired"], 1)
            self.assertEqual(first["pruned_records"], 0, "fresh terminal records are kept")
            root = jobs.resolve(strict=False).parent
            record_file = next((root / "pending-delivery").glob("*/*.json"))
            self.assertTrue(record_file.is_file())
            old = time.time() - JOIN.pending_delivery.TERMINAL_RETENTION_SECONDS - 60
            os.utime(record_file, (old, old))
            second = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(second["pruned_records"], 1)
            self.assertFalse(record_file.exists())
            self.assertFalse(record_file.with_name(record_file.name + ".lock").exists())
            self.assertTrue(JOIN.pending_delivery.tombstone_path(record_file).is_file())
            # Review round 1, B1: the append-only row must not resurrect the
            # delivered receipt as a fresh `pending` obligation.
            JOIN.reconcile_pending_delivery(jobs)
            outcome = JOIN.ensure_completion_record(jobs, "att-reconcile-p", {}, now=0.0)
            self.assertEqual((outcome.path, outcome.reason), (None, "record-retired"))
            self.assertFalse(record_file.exists(), "pruned record resurrected")

    def test_never_expires_a_record_whose_owning_process_is_alive(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            alive_ancestry = (str(os.getpid()), D.process_start_ticks(os.getpid()))
            jobs.write_text(
                self._row("att-reconcile-d", ancestry=alive_ancestry) + "\n", encoding="utf-8"
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-d", "completed-marker"))
            self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, "att-reconcile-d"))
            JOIN.reconcile_pending_delivery(jobs)
            second = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(second["expired"], 0)
            root = jobs.resolve(strict=False).parent
            record_file = next((root / "pending-delivery").glob("*/*.json"))
            record = json.loads(record_file.read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "pending")

    def test_never_expires_a_record_whose_owning_process_is_only_inaccessible(self):
        # F-1 regression: a permission/namespace/procfs denial ("inaccessible")
        # must not be conflated with "missing" and expire a live session's
        # pending record. `_proc_observation` is dispatch_contract's own
        # distinguishing primitive (PermissionError -> "inaccessible" vs
        # FileNotFoundError -> "missing"); patching it directly is the exact
        # boundary the review's suggested fix names.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            ancestry = ("424242", "111222333")
            jobs.write_text(
                self._row("att-reconcile-f", ancestry=ancestry) + "\n", encoding="utf-8"
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-f", "completed-marker"))
            # Patch from the very first pass: the fixture pid is synthetic
            # and not a real process, so an unpatched real `_proc_observation`
            # would itself report "missing" and mask the regression this
            # test is for.
            with patch_split(
                D, "_proc_observation", return_value=("inaccessible", "", "")
            ):
                self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, "att-reconcile-f"))
                JOIN.reconcile_pending_delivery(jobs)
                second = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(second["expired"], 0)
            root = jobs.resolve(strict=False).parent
            record_file = next((root / "pending-delivery").glob("*/*.json"))
            record = json.loads(record_file.read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "pending")

    def test_never_expires_when_ancestry_fields_are_absent(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row("att-reconcile-e") + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(jobs, "att-reconcile-e", "completed-marker"))
            self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, "att-reconcile-e"))
            JOIN.reconcile_pending_delivery(jobs)
            second = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(second["expired"], 0)
            self.assertEqual(second["skipped"], 1)
            root = jobs.resolve(strict=False).parent
            record_file = next((root / "pending-delivery").glob("*/*.json"))
            record = json.loads(record_file.read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "pending")

    def test_no_delivery_rows_is_a_clean_no_op(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text("fixture\n", encoding="utf-8")
            result = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(result, {"expired": 0, "skipped": 0,
                                  "pruned_records": 0, "pruned_locks": 0, "prune_skipped": 0})


class RefusalWriterOwnFailureStaysSilentTest(unittest.TestCase):
    """Review round 1 🟡5 (residual R7, left explicit rather than fixed):
    `_log_pending_delivery_refusal`/`log_delivery_refusal` is the durable
    trace every `reconcile()` call site now writes when its own reconcile
    attempt fails (C47-14). But the writer's *own* `mkdir`/`open`/`write`
    failure is still caught by a bare `except OSError: pass` -- there is no
    secondary durable surface for "the refusal ledger itself is gone", only
    whatever stderr the caller happens to emit next to it. Framing this
    cycle explicitly ruled a new durable fallback surface out of scope (R7);
    this test does not add one. It only pins the current, honestly
    unobservable-past-stderr behavior so a future change to it is a visible
    diff, not a silent regression in either direction."""

    def test_mkdir_failure_in_the_writer_itself_raises_nothing_and_leaves_no_record(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            log_dir = Path(td) / "logs"
            with mock.patch.object(
                OBS.os, "mkdir", side_effect=OSError("simulated refusal-ledger mkdir failure")
            ):
                JOIN.log_delivery_refusal(jobs, "att-writer-failure", "some-reason")
            # No exception escaped (verified by reaching this line), and --
            # this is the gap review 🟡5 flags -- no trace of the failed
            # write survives anywhere on disk either.
            self.assertFalse(log_dir.exists())


class HyphenModuleNoDataclassInvariantTest(unittest.TestCase):
    """D0: a hyphenated CLI module (e.g. claude-session-supervisor.py) is
    loaded here via file-spec without `sys.modules` registration (see SPEC
    above, which explicitly opts back in). A module-level `@dataclass` in
    such a module dies at import: CPython's `_is_type` resolves string
    annotations (from `from __future__ import annotations`) via
    `sys.modules.get(cls.__module__).__dict__`, which is `None` when the
    module was never registered. Ban the decorator mechanically instead of
    relying on every future file-spec load site to remember."""

    def test_no_hyphenated_utility_module_combines_future_annotations_with_a_module_level_dataclass(self):
        # The precise defect condition (reproduced above by hand for
        # claude-session-supervisor.py): `from __future__ import annotations`
        # makes every annotation a string, and a module-level `@dataclass`
        # then forces CPython to resolve those strings via
        # `sys.modules[cls.__module__]`, which is unset for an unregistered
        # file-spec load. A hyphenated module without future annotations does
        # not hit this path, so it is not flagged here.
        import ast

        offenders = []
        for path in sorted(HERE.glob("*-*.py")):
            if path.name.endswith(".test.py"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            has_future_annotations = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            if not has_future_annotations:
                continue
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                for deco in node.decorator_list:
                    target = deco.func if isinstance(deco, ast.Call) else deco
                    name = getattr(target, "id", None) or getattr(target, "attr", None)
                    if name == "dataclass":
                        offenders.append(f"{path.name}:{node.name}")
        self.assertEqual(offenders, [], offenders)


class RouteCompletionEvidenceReviewConflictTest(unittest.TestCase):
    """P-4: contradictory review evidence never completes a route node."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.worktree = self.base / "repo"
        self.worktree.mkdir()
        subprocess.run(["git", "init", "-q", str(self.worktree)], check=True)
        self.root = self.base / ".agent_reports"
        self.root.mkdir()
        env = mock.patch.dict(os.environ, {"AGENT_ARTIFACT_ROOT": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.artifact = self.root / "phase_review.md"

    def metadata(self, *, worker_type):
        log = self.base / f"attempt-{worker_type}.jsonl"
        rows = [
            {"type": "turn.started"},
            {"type": "item.completed", "item": {
                "type": "agent_message",
                "text": f"artifact: {self.artifact}\nverdict: PASS\nblocker: none",
            }},
            {"type": "turn.completed"},
        ]
        log.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        return {
            "log_file": str(log),
            "artifact_root": str(self.root),
            "worker_type": worker_type,
        }

    def test_a_pass_envelope_over_a_fail_artifact_cannot_complete_the_node(self):
        self.artifact.write_text("## 평결: FAIL\n\nblocking: one\n", encoding="utf-8")
        artifact, reason = JOIN.route_completion_evidence(
            self.metadata(worker_type="review"), worktree=str(self.worktree))
        self.assertIsNone(artifact)
        self.assertEqual(reason, "evidence-not-pass")

    def test_join_closes_a_pass_over_its_own_reports_refusal_and_never_runs_completion(self):
        for said, note, why in (("FAIL", "completed-review-blocking", "typed-review-blocking"),
                                ("BLOCKED", "dead-invalid-envelope",
                                 "evidence-review-verdict-conflict:artifact-blocked-envelope-pass")):
            with self.subTest(report=said):
                self.artifact.write_text(f"## 평결: {said}\n", encoding="utf-8")
                metadata = {**self.metadata(worker_type="review"), "route_file": "/unused", "route_node": "review"}
                child = JOIN.ChildRow(0, "open", "review", "att-review",
                                      "2026\topen\t/repo\t" + str(self.worktree) + "\treview\t", metadata)
                with mock.patch.object(JOIN, "settle_exited_owner_terminal", return_value=None), \
                     mock.patch.object(JOIN, "_close_invalid_envelope_child", return_value=True) as close, \
                     mock.patch.object(JOIN, "complete_route_with_budget") as execute:
                    reason = JOIN.close_finished_child(child, jobs=self.base / "jobs.log")
                self.assertEqual(reason, "", "closed, so its parent is told")
                self.assertEqual((close.call_args.kwargs["note"], close.call_args.kwargs["reason"]), (note, why))
                execute.assert_not_called()

    def test_agreement_and_non_review_workers_are_untouched(self):
        self.artifact.write_text("## 평결: PASS\n", encoding="utf-8")
        agreed, reason = JOIN.route_completion_evidence(
            self.metadata(worker_type="review"), worktree=str(self.worktree))
        self.assertEqual((agreed, reason), (str(self.artifact), ""))
        # the same contradiction on a stage worker stays evidence: the check is
        # about a review's own stated verdict, not about artifact bodies at large
        self.artifact.write_text("## 평결: FAIL\n", encoding="utf-8")
        stage, stage_reason = JOIN.route_completion_evidence(
            self.metadata(worker_type="stage"), worktree=str(self.worktree))
        self.assertEqual((stage, stage_reason), (str(self.artifact), ""))


class ExactReviewClassifierSignatureTest(unittest.TestCase):
    def test_process_quiescence_annotation_resolves(self):
        hints = typing.get_type_hints(JOIN.classify_exact_route_free_review_outcome)
        self.assertIs(hints["quiescence"], D.ProcessQuiescence)
        parameters = inspect.signature(
            JOIN.classify_exact_route_free_review_outcome
        ).parameters
        self.assertEqual(
            tuple(parameters[name].kind for name in (
                "jobs", "expected_attempt_id", "expected_pid",
                "expected_pid_start", "expected_pgid", "quiescence",
            )),
            (inspect.Parameter.KEYWORD_ONLY,) * 6,
        )


class RouteFreeReviewMissingResultTest(unittest.TestCase):
    """plan.md item 5: the route-free review absent-envelope branch (formerly
    a bare note="dead-missing-result") now runs the same typed classifier
    (`missing_result_terminal`) as the route-bound branch and reap-watch, so
    an OpenCode usage-limit death upgrades to dead-capacity there too."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.jobs = self.base / "jobs.log"

    def _seed(self, attempt_id: str, log_file: Path) -> None:
        metadata = {
            "attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "worker_type": "review",
            "launch_lifecycle": "foreground-scoped", "attempt_id": attempt_id,
            "pid": "123", "pid_start": "456", "pgid": "123", "pid_ns": "pid:[1]",
            "pid_observer_ns": "pid:[1]", "harness": "opencode",
            "log_file": str(log_file),
        }
        pipe = ",".join(f"{key}={value}" for key, value in metadata.items())
        self.jobs.write_text(
            f"2026-08-09T00:00:00Z\topen\t{self.base}\t{self.base}\treview\t{pipe}\n",
            encoding="utf-8",
        )

    def test_route_free_review_opencode_capacity_upgrades_from_missing_result(self):
        attempt_id = "att-review-free-capacity"
        log_file = self.base / "worker.jsonl"
        log_file.write_text(
            json.dumps({"type": "step_start", "sessionID": "ses_reviewcap111"}) + "\n",
            encoding="utf-8",
        )
        self._seed(attempt_id, log_file)
        D.seal_foreground_result(
            self.jobs, attempt_id, 123, "456", 123,
            exit_code=0, failure="", group_empty=True,
        )
        server_log_dir = (
            self.base / ".dispatch" / "opencode-runtime" / attempt_id
            / "data" / "opencode" / "log"
        )
        server_log_dir.mkdir(parents=True)
        server_log = server_log_dir / "opencode.log"
        server_log.write_text(
            json.dumps({
                "level": "ERROR", "time": "2026-08-09T00:00:05Z",
                "session": {"id": "ses_reviewcap111"},
                "error": {"error": "Monthly usage limit reached. Resets in 13 days"},
            }) + "\n",
            encoding="utf-8",
        )
        row = JOIN.exact_attempt_row(self.jobs, attempt_id)
        decision = JOIN.classify_exact_route_free_review_outcome(
            row, jobs=self.jobs, expected_attempt_id=attempt_id,
            expected_pid=123, expected_pid_start="456", expected_pgid=123,
            quiescence=D.ProcessQuiescence("quiescent", "group-empty"),
        )
        self.assertEqual(decision.note, "dead-capacity")
        self.assertEqual(decision.close_action, "typed-close")
        self.assertIsNotNone(decision.evidence)
        self.assertEqual(decision.evidence["failure_class"], "capacity")
        self.assertEqual(decision.evidence["capacity_log"], str(server_log))


class JoinClosureBlockedTest(unittest.TestCase):
    """plan.md item 8: a proven-permanent `owner_completion_state` block stops
    the wasteful per-tick `settlement()` retry and fires exactly one
    `closure-blocked` supervision notice, instead of retrying forever."""

    def _blocked_owner_row(self):
        meta = {
            "attempt_id": "att-blocked-owner", "attempt_schema_version": "2",
            "workflow_completion": "runtime-v1", "worker_type": "owner", "dispatch_depth": "1",
            "failure_class": "pass", "launch_outcome": "reaped-before-publish",
            "registered_worker": "1",
        }
        raw = "\t".join([
            "2026-09-24T00:00:00Z", "done", "/w", "/w", "owner",
            ",".join(f"{k}={v}" for k, v in meta.items()),
        ])
        return JOIN.ChildRow(order=0, status="done", slug="owner",
                              attempt_id="att-blocked-owner", raw=raw, metadata=meta)

    def test_blocked_owner_skips_settlement_and_fires_one_notice(self):
        row = self._blocked_owner_row()
        settlement_calls = []
        notices = []

        def settlement(child_row, _previous=None):
            settlement_calls.append(child_row.attempt_id)
            return {"attempt_id": child_row.attempt_id, "closed": False,
                    "reason": "should-not-be-called"}

        def fake_materialize(jobs, attempts, *, reason):
            notices.append((set(attempts), reason))
            return []

        jobs = Path("/nonexistent/jobs.log")
        with mock.patch.object(
                TERMINAL, "owner_completion_state",
                return_value=TERMINAL.CompletionState("blocked", "completion-attempt-not-current")), \
             mock.patch.object(dispatch_supervision, "materialize", side_effect=fake_materialize):
            receipt = JOIN._join_snapshot(
                jobs=jobs, initial=[row], refresh=lambda _attempts: [row],
                identity={"parent_attempt_id": "att-blocked-owner"},
                interval=0.01, timeout=0.05, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=jobs, settlement=settlement,
            )
        self.assertEqual(settlement_calls, [])
        # Every child of the join is blocked (item 8, unfinishable-watch): a
        # proven-permanent verdict is never worth waiting out the join's own
        # timeout for -- the join records the one closure-blocked notice and
        # hands back a typed ready receipt on the very first tick instead.
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(notices, [({"att-blocked-owner"}, "closure-blocked")])
        self.assertEqual(receipt["children"][0]["readiness"], "ready")
        self.assertEqual(receipt["children"][0]["required_action"], "inspect-recovery")
        self.assertEqual(receipt["children"][0]["reason"], "closure-blocked:completion-attempt-not-current")

    def test_blocked_batch_returns_ready_receipt_without_waiting_out_timeout(self):
        """Red before the fix: this used to loop until `timeout` (0.05s here,
        but the sidecar's real deadline is about a day) instead of returning
        promptly once the one closure-blocked notice is durably recorded."""
        row = self._blocked_owner_row()
        started = {"count": 0}

        def refresh(_attempts):
            started["count"] += 1
            return [row]

        jobs = Path("/nonexistent/jobs.log")
        with mock.patch.object(
                TERMINAL, "owner_completion_state",
                return_value=TERMINAL.CompletionState("blocked", "completion-evidence-hash-mismatch")), \
             mock.patch.object(dispatch_supervision, "materialize", return_value=[]):
            receipt = JOIN._join_snapshot(
                jobs=jobs, initial=[row], refresh=refresh,
                identity={"parent_attempt_id": "att-blocked-owner"},
                # A join timeout of an hour would still return instantly if
                # the fix works -- proving this never depends on hitting the
                # ordinary per-join timeout path at all.
                interval=0.01, timeout=3600.0, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=None, settlement=None,
            )
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(started["count"], 1)
        self.assertEqual(
            receipt["children"][0]["reason"], "closure-blocked:completion-evidence-hash-mismatch")
        self.assertEqual(receipt["children"][0]["required_action"], "inspect-recovery")

    def test_relaunched_join_over_already_notified_blocked_attempt_publishes_no_second_notice(self):
        """`_join_snapshot` keeps no cross-process notice-sent flag -- a
        relaunched join (a brand new process, brand new local state) must
        still avoid a second notice. That guarantee lives entirely in
        `materialize()`'s own deterministic-identity idempotency (sha256 of
        the receipt selects the pending-delivery id; `pending_delivery.create`
        then converges N triggers on the one file, O_EXCL). Two independent
        `_join_snapshot` calls over the exact same still-blocked batch must
        therefore ask `materialize()` for the exact same (attempts, reason) --
        proving no per-process nonce enters the notice identity."""
        row = self._blocked_owner_row()
        notices = []

        def fake_materialize(jobs, attempts, *, reason):
            notices.append((set(attempts), reason))
            return []

        jobs = Path("/nonexistent/jobs.log")
        with mock.patch.object(
                TERMINAL, "owner_completion_state",
                return_value=TERMINAL.CompletionState("blocked", "completion-attempt-not-current")), \
             mock.patch.object(dispatch_supervision, "materialize", side_effect=fake_materialize):
            for _ in range(2):
                receipt = JOIN._join_snapshot(
                    jobs=jobs, initial=[row], refresh=lambda _attempts: [row],
                    identity={"parent_attempt_id": "att-blocked-owner"},
                    interval=0.01, timeout=3600.0, liveness_command=None,
                    liveness_probe_timeout=1.0, env=None, recovery=None,
                    observation_jobs=None, settlement=None,
                )
                self.assertEqual(receipt["state"], "ready")
        self.assertEqual(notices, [
            ({"att-blocked-owner"}, "closure-blocked"),
            ({"att-blocked-owner"}, "closure-blocked"),
        ])


    def test_producer_finalize_refusal_holds_settlement_and_returns_ready_receipt(self):
        """The deterministic finalize refusal is the same proven-permanent
        block shape: one closure-blocked notice, no settlement retry."""
        row = self._blocked_owner_row()
        settlement_calls = []
        notices = []

        def settlement(child_row, _previous=None):
            settlement_calls.append(child_row.attempt_id)
            return {"attempt_id": child_row.attempt_id, "closed": False,
                    "reason": "should-not-be-called"}

        def fake_materialize(jobs, attempts, *, reason):
            notices.append((set(attempts), reason))
            return []

        jobs = Path("/nonexistent/jobs.log")
        with mock.patch.object(
                TERMINAL, "owner_completion_state",
                return_value=TERMINAL.CompletionState("blocked", "producer-finalize-refused")), \
             mock.patch.object(dispatch_supervision, "materialize", side_effect=fake_materialize):
            receipt = JOIN._join_snapshot(
                jobs=jobs, initial=[row], refresh=lambda _attempts: [row],
                identity={"parent_attempt_id": "att-blocked-owner"},
                interval=0.01, timeout=0.05, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=jobs, settlement=settlement,
            )
        self.assertEqual(settlement_calls, [])
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(notices, [({"att-blocked-owner"}, "closure-blocked")])
        self.assertEqual(receipt["children"][0]["readiness"], "ready")
        self.assertEqual(receipt["children"][0]["required_action"], "inspect-recovery")
        self.assertEqual(receipt["children"][0]["reason"],
                         "closure-blocked:producer-finalize-refused")

    def test_transient_finalize_refusal_keeps_settling(self):
        row = self._blocked_owner_row()
        settlement_calls = []

        def settlement(child_row, _previous=None):
            settlement_calls.append(child_row.attempt_id)
            return {"attempt_id": child_row.attempt_id, "closed": False,
                    "reason": "producer-finalize-failed"}

        jobs = Path("/nonexistent/jobs.log")
        with mock.patch.object(
                TERMINAL, "owner_completion_state",
                return_value=TERMINAL.CompletionState("pending", "route-closed")):
            JOIN._join_snapshot(
                jobs=jobs, initial=[row], refresh=lambda _attempts: [row],
                identity={"parent_attempt_id": "att-blocked-owner"},
                interval=0.01, timeout=0.05, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=None, settlement=settlement,
            )
        self.assertTrue(settlement_calls)


class MaterializeAfterTerminalCloseHoldTest(unittest.TestCase):
    """The reaper/supervisor trace also settles; a held deterministic refusal
    must stop there too, while an ordinary pending settlement still runs."""

    def _row(self):
        meta = {"attempt_id": "att-held-owner", "workflow_completion": "runtime-v1",
                "worker_type": "owner"}
        raw = "\t".join([
            "2026-09-24T00:00:00Z", "done", "/w", "/w", "owner",
            ",".join(f"{k}={v}" for k, v in meta.items()),
        ])
        return JOIN.ChildRow(order=0, status="done", slug="owner",
                             attempt_id="att-held-owner", raw=raw, metadata=meta)

    def test_a_held_producer_finalize_refusal_is_not_settled_again(self):
        row = self._row()
        settled = []
        with mock.patch.object(JOIN, "current_attempt_row", return_value=row), \
             mock.patch.object(JOIN, "materialize_pending_delivery") as materialize, \
             mock.patch("dispatch_owner_input.materialize_unresolved"), \
             mock.patch.object(
                 TERMINAL, "owner_completion_state",
                 return_value=TERMINAL.CompletionState("blocked", "producer-finalize-refused")), \
             mock.patch.object(TERMINAL, "settle_owner_completion",
                               side_effect=lambda *a, **k: settled.append(a)):
            result = JOIN.materialize_after_terminal_close(
                Path("/nonexistent/jobs.log"), "att-held-owner")
        self.assertEqual(settled, [])
        # Only as a refused result, which never becomes a deliverable record.
        materialize.assert_called_once()
        self.assertEqual(materialize.call_args.kwargs["refused"], "admission-blocked")
        self.assertIs(result, materialize.return_value)

    def test_a_pending_owner_still_settles(self):
        row = self._row()
        settled = []
        with mock.patch.object(JOIN, "current_attempt_row", return_value=row), \
             mock.patch.object(JOIN, "materialize_pending_delivery", return_value=Path("/delivery")), \
             mock.patch("dispatch_owner_input.materialize_unresolved"), \
             mock.patch("dispatch_replacement.accept_terminal_delivery_duty"), \
             mock.patch.object(
                 TERMINAL, "owner_completion_state",
                 return_value=TERMINAL.CompletionState("pending", "route-closed")), \
             mock.patch.object(TERMINAL, "settle_owner_completion",
                               side_effect=lambda *a, **k: settled.append(a)):
            result = JOIN.materialize_after_terminal_close(
                Path("/nonexistent/jobs.log"), "att-held-owner")
        self.assertEqual(len(settled), 1)
        self.assertEqual(result, Path("/delivery"))


class MaterializeReasonTest(unittest.TestCase):
    """Every `None` from the creator names its reason, once, in the one existing refusal log."""

    CURRENT_METADATA = MaterializePendingDeliveryTest.CURRENT_METADATA
    ATTEMPT = "att-reason-fixture"

    def _jobs(self, td, *, intent=True, runtime_v1=False, launched_days=1.0, log=None):
        jobs = Path(td) / "jobs.log"
        extra = ",workflow_completion=runtime-v1,worker_type=owner" if runtime_v1 else ""
        extra += f",log_file={log}" if log else ""
        launched = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - launched_days * 86400))
        pipe = ",".join([
            self.CURRENT_METADATA, f"attempt_id={self.ATTEMPT}",
            "parent_attempt_id=att-reason-parent", "parent_completion_delivery=claude-parent-runtime",
            "parent_sid=sess-reason-fixture", "route_id=rt-reason-fixture", "route_node=execute",
            "harness=claude"]) + extra
        jobs.write_text(f"{launched}\topen\t/r\t/w\texecute\t{pipe}\n", encoding="utf-8")
        self.assertTrue(D.close_attempt_row(jobs, self.ATTEMPT, "completed-marker"))
        if not intent:
            text = jobs.read_text(encoding="utf-8").replace("delivery_intent=1", "delivery_intent=0")
            jobs.write_text(text, encoding="utf-8")
        return jobs

    def _log(self, td):
        path = Path(td) / "logs" / JOIN.PENDING_DELIVERY_LOG
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] \
            if path.is_file() else []

    def _ask(self, jobs, times, reasons, **kwargs):
        previous = None
        for _ in range(times):
            heard = []
            result = JOIN.materialize_after_terminal_close(
                jobs, self.ATTEMPT, on_reason=heard.append, previous_reason=previous, **kwargs)
            self.assertIsNone(result)
            reasons.append(heard[-1])
            previous = (self.ATTEMPT, heard[-1])

    def test_a_missing_row_is_named_and_written_once_however_often_it_is_asked(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            reasons = []
            self._ask(jobs, 20, reasons)
            self.assertEqual(set(reasons), {"row-missing"})
            lines = self._log(td)
            self.assertEqual([(l["attempt_id"], l["reason"]) for l in lines],
                             [(self.ATTEMPT, "row-missing")])

    def test_a_row_without_intent_is_named_but_never_written(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = self._jobs(td, intent=False)
            reasons = []
            self._ask(jobs, 3, reasons)
            self.assertEqual(set(reasons), {"no-intent"})
            self.assertEqual(self._log(td), [])

    def test_an_unadmitted_result_names_its_state_and_a_changed_state_adds_one_line(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = self._jobs(td)
            reasons = []
            with mock.patch.object(JOIN, "owner_delivery_admission", return_value="pending"):
                self._ask(jobs, 20, reasons)
            self.assertEqual(set(reasons), {"admission-pending"})
            self.assertEqual([l["reason"] for l in self._log(td)], ["admission-pending"])
            reasons = []
            with mock.patch.object(JOIN, "owner_delivery_admission", return_value="unknown"):
                JOIN.materialize_after_terminal_close(
                    jobs, self.ATTEMPT, on_reason=reasons.append,
                    previous_reason=(self.ATTEMPT, "admission-pending"))
            self.assertEqual(reasons, ["admission-unknown"])
            self.assertEqual([l["reason"] for l in self._log(td)],
                             ["admission-pending", "admission-unknown"])
            self.assertTrue(all(l["event"] == "delivery-persistence-held" for l in self._log(td)))

    def test_a_blocked_and_an_unsettled_owner_result_each_name_their_reason(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = self._jobs(td, runtime_v1=True)
            reasons = []
            with mock.patch.object(
                    TERMINAL, "owner_completion_state",
                    return_value=TERMINAL.CompletionState("blocked", "producer-finalize-refused")):
                self._ask(jobs, 3, reasons)
            self.assertEqual(set(reasons), {"admission-blocked"})
            reasons = []
            with mock.patch.object(
                    TERMINAL, "owner_completion_state",
                    return_value=TERMINAL.CompletionState("pending", "route-closed")), \
                 mock.patch.object(TERMINAL, "settle_owner_completion", return_value=TERMINAL.TerminalCommitResult(
                     "recoverable", "child-not-quiescent", "")):
                self._ask(jobs, 3, reasons)
            self.assertEqual(set(reasons), {"settlement-recoverable:child-not-quiescent"})
            self.assertEqual([l["reason"] for l in self._log(td)],
                             ["admission-blocked", "settlement-recoverable:child-not-quiescent"])

    def test_a_log_that_cannot_be_written_changes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = self._jobs(td)
            reasons = []
            with mock.patch("dispatch_observation_log.append_record", side_effect=OSError("disk")), \
                 mock.patch.object(JOIN, "owner_delivery_admission", return_value="pending"):
                self._ask(jobs, 2, reasons)
            self.assertEqual(set(reasons), {"admission-pending"})
            path = jobs.read_text(encoding="utf-8")
            self.assertIn("delivery_intent=1", path)

    def test_a_carrier_asking_again_makes_exactly_one_record_once_admitted(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = self._jobs(td)
            memo = {}
            with mock.patch.object(JOIN, "owner_delivery_admission", return_value="pending"):
                for turn in range(5):
                    outcome = JOIN.ensure_completion_record(jobs, self.ATTEMPT, memo, now=float(turn * 400))
                self.assertIsNone(outcome.path)
                self.assertEqual(outcome.reason, "admission-pending")
            made = JOIN.ensure_completion_record(jobs, self.ATTEMPT, memo, now=10_000.0)
            self.assertIsNotNone(made.path)
            self.assertEqual(len(list((Path(td) / "pending-delivery").glob("*/*.json"))), 1)
            again = JOIN.ensure_completion_record(jobs, self.ATTEMPT, {}, now=20_000.0)
            self.assertEqual((again.reason, again.wait), ("record-present", False))
            self.assertEqual(len(list((Path(td) / "pending-delivery").glob("*/*.json"))), 1)

    def _refused(self, reason, result="needs-owner"):
        """The settlement of a runtime-v1 owner that refuses with ``reason`` every time."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(
            TERMINAL, "owner_completion_state",
            return_value=TERMINAL.CompletionState("pending", "route-closed")))
        self.settle = stack.enter_context(mock.patch.object(
            TERMINAL, "settle_owner_completion",
            return_value=TERMINAL.TerminalCommitResult(result, reason, "")))
        return stack

    def _record(self, td):
        import dispatch_pending_delivery as PD
        paths = list((Path(td) / "pending-delivery").glob("*/*.json"))
        return PD._read_unlocked(paths[0]) if paths else None

    def test_a_refusal_older_than_the_notice_ttl_closes_the_delivery_with_its_last_reason(self):
        import dispatch_pending_delivery as PD
        for result, reason in (("needs-owner", "terminal-marker-not-current"),
                               ("recoverable", "recovery-unavailable"),
                               ("ineligible", "producer-binding-required")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as td:
                jobs = self._jobs(td, runtime_v1=True, launched_days=8)
                refusal = f"settlement-{result}:{reason}"
                memo = {}
                with self._refused(reason, result):
                    first = JOIN.ensure_completion_record(jobs, self.ATTEMPT, memo, now=0.0)
                    self.assertEqual((first.path, first.reason), (None, refusal))
                    record = self._record(td)
                    self.assertEqual(
                        (record["state"], record["expiry_reason"], record["expiry_actor"],
                         record["expiry_detail"], record["attempts"]),
                        ("expired", "pending-delivery-ttl-exceeded", PD.EXPIRY_ACTOR, refusal, 0))
                    # No carrier can take it, and nobody asks the settlement again.
                    self.assertNotIn(record["state"], PD.OPEN_STATES)
                    again = JOIN.ensure_completion_record(jobs, self.ATTEMPT, memo, now=10_000.0)
                    self.assertEqual((again.reason, again.wait), ("record-present", False))
                    self.assertEqual(self.settle.call_count, 1)
                row = JOIN.current_attempt_row(jobs, self.ATTEMPT)
                self.assertTrue(JOIN.completion_delivery_finished(jobs, row.metadata))
                self.assertTrue(JOIN.completion_retry_over(jobs, row.raw.split("\t"), row.metadata))
                self.assertEqual([l["reason"] for l in self._log(td)], [refusal])

    def test_a_run_that_just_ended_keeps_being_settled_after_the_same_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "owner.log"      # launched long ago, but its log was written just now
            log.write_text("{}\n", encoding="utf-8")
            for days, name in ((6, None), (30, log)):
                with self.subTest(days=days):
                    jobs = self._jobs(td, runtime_v1=True, launched_days=days, log=name)
                    memo = {}
                    with self._refused("recovery-unavailable", "recoverable"):
                        for turn in range(4):
                            outcome = JOIN.ensure_completion_record(
                                jobs, self.ATTEMPT, memo, now=float(turn * 400))
                            self.assertEqual((outcome.path, outcome.wait), (None, True))
                        self.assertEqual(self.settle.call_count, 4)
                    self.assertIsNone(self._record(td))
                    row = JOIN.current_attempt_row(jobs, self.ATTEMPT)
                    self.assertFalse(JOIN.completion_retry_over(jobs, row.raw.split("\t"), row.metadata))
            # The refusal passed (a mount came back): the result is delivered as before.
            with mock.patch.object(TERMINAL, "owner_completion_state",
                                   return_value=TERMINAL.CompletionState("complete")), \
                 mock.patch.object(TERMINAL, "settle_owner_completion",
                                   return_value=TERMINAL.TerminalCommitResult("completed")):
                made = JOIN.ensure_completion_record(jobs, self.ATTEMPT, {}, now=0.0)
            self.assertIsNotNone(made.path)
            self.assertEqual(self._record(td)["state"], "pending")

    def test_age_never_closes_a_result_whose_own_work_has_not_all_ended(self):
        """What the owner's settlement counts decides, whatever the refusal says
        (`artifact_producer.test.py` runs the same through the real settlement)."""
        launched = "2026-01-01T00:00:00Z"
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        started = Path(f"/proc/{sleeper.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        parent, route = f"parent_attempt_id={self.ATTEMPT}", "route_id=rt-reason-fixture"
        for name, status, extra, kept in (
                ("open child", "open", parent, True),
                ("open row of its route", "running", route, True),
                ("child whose log was written just now", "done", parent + ",log_file={log}", True),
                ("child whose process still runs", "done",
                 f"{parent},pid={sleeper.pid},pid_start={started}", True),
                ("child that ended long ago", "done", parent, False),
                ("open row of other work", "open", "parent_attempt_id=att-other,route_id=rt-other", False)):
            with self.subTest(name), tempfile.TemporaryDirectory() as td:
                log = Path(td) / "child.log"
                log.write_text("{}\n", encoding="utf-8")
                jobs = self._jobs(td, runtime_v1=True, launched_days=30)
                with jobs.open("a", encoding="utf-8") as stream:
                    stream.write(f"{launched}\t{status}\t/r\t/w\tchild\tattempt_schema_version=2,"
                                 f"attempt_id=att-child,{extra.format(log=log)}\n")
                with self._refused("terminal-marker-not-current"):
                    outcome = JOIN.ensure_completion_record(jobs, self.ATTEMPT, {}, now=0.0)
                self.assertEqual((outcome.path, outcome.wait), (None, True))
                self.assertEqual(self._record(td) is None, kept)
                row = JOIN.current_attempt_row(jobs, self.ATTEMPT)
                self.assertEqual(
                    JOIN.completion_retry_over(jobs, row.raw.split("\t"),
                                               {**row.metadata, "delivery_intent": "0"}), not kept)

    def test_an_old_row_whose_sealed_intent_is_broken_names_its_refusal_once(self):
        for name, pattern, value in (("missing", r",delivery_receipt_b64=[^,]*", ""),
                                     ("undecodable", r"delivery_receipt_b64=[^,]*", "delivery_receipt_b64=!!"),
                                     ("other digest", r"delivery_receipt_digest=[^,]*",
                                      "delivery_receipt_digest=" + "f" * 64)):
            with self.subTest(name), tempfile.TemporaryDirectory() as td:
                jobs = self._jobs(td, runtime_v1=True, launched_days=30)
                text, changed = re.subn(pattern, value, jobs.read_text(encoding="utf-8"))
                self.assertEqual(changed, 1)
                jobs.write_text(text, encoding="utf-8")
                memo = {}
                with self._refused("terminal-marker-not-current"):
                    for turn in range(4):
                        outcome = JOIN.ensure_completion_record(
                            jobs, self.ATTEMPT, memo, now=float(turn * 400))
                    self.assertEqual(self.settle.call_count, 4)
                self.assertEqual((outcome.path, outcome.wait), (None, True))
                self.assertIsNone(self._record(td))
                self.assertEqual([l["reason"] for l in self._log(td)],
                                 ["settlement-needs-owner:terminal-marker-not-current"])

    def test_a_refusal_never_rewrites_a_delivered_record_or_owes_one_nobody_asked_for(self):
        import dispatch_pending_delivery as PD
        with tempfile.TemporaryDirectory() as td:
            jobs = self._jobs(td, runtime_v1=True, launched_days=30, intent=False)
            with self._refused("recovery-unavailable", "recoverable"):
                self.assertIsNone(JOIN.materialize_after_terminal_close(jobs, self.ATTEMPT))
            self.assertIsNone(self._record(td))
            jobs = self._jobs(td, runtime_v1=True, launched_days=30)
            row = JOIN.current_attempt_row(jobs, self.ATTEMPT)
            path = PD.record_path(Path(td), row.metadata["parent_sid"], row.metadata["delivery_id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            PD.tombstone_path(path).write_text("{}", encoding="utf-8")
            with self._refused("recovery-unavailable", "recoverable"):
                self.assertIsNone(JOIN.materialize_after_terminal_close(jobs, self.ATTEMPT))
            self.assertFalse(path.exists())

    def test_a_pruned_record_is_never_made_again(self):
        import dispatch_pending_delivery as PD
        with tempfile.TemporaryDirectory() as td:
            jobs = self._jobs(td)
            path = JOIN.materialize_after_terminal_close(jobs, self.ATTEMPT)
            self.assertIsNotNone(path)
            root = Path(td)
            PD.tombstone_path(path).write_text("{}", encoding="utf-8")
            path.unlink()
            outcome = JOIN.ensure_completion_record(jobs, self.ATTEMPT, {}, now=0.0)
            self.assertEqual((outcome.path, outcome.reason, outcome.wait), (None, "record-retired", False))
            self.assertFalse(path.exists())


class SettlementBackoffTest(unittest.TestCase):
    """plan.md item 8: a repeated identical settlement outcome backs its retry
    interval off 2 -> 4 -> ... -> 60s instead of re-driving the same
    permanent-story settlement transaction every 2s forever; a changed
    outcome or a changed registry resets to 2s."""

    def _pending_row(self):
        meta = {
            "attempt_id": "att-pending-owner", "attempt_schema_version": "2",
            "workflow_completion": "runtime-v1", "worker_type": "owner", "dispatch_depth": "1",
            "failure_class": "pass", "launch_outcome": "reaped-before-publish",
            "registered_worker": "1",
        }
        raw = "\t".join([
            "2026-09-24T00:00:00Z", "done", "/w", "/w", "owner",
            ",".join(f"{k}={v}" for k, v in meta.items()),
        ])
        return JOIN.ChildRow(order=0, status="done", slug="owner",
                              attempt_id="att-pending-owner", raw=raw, metadata=meta)

    def test_identical_outcome_backs_off(self):
        row = self._pending_row()
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text("unrelated registry content\n", encoding="utf-8")
            settlement_call_times = []
            # A fake monotonic clock advancing a fixed step per call keeps this
            # deterministic and fast: every call site inside the loop (elapsed,
            # per-attempt throttle, outer timeout) shares the same clock, so a
            # bigger interval genuinely skips more clock advances between calls.
            clock = {"t": 0.0}

            def fake_monotonic():
                clock["t"] += 0.5
                return clock["t"]

            def settlement(child_row, _previous=None):
                settlement_call_times.append(clock["t"])
                return {"attempt_id": child_row.attempt_id, "closed": False,
                        "reason": "same-every-time"}

            with mock.patch.object(TERMINAL, "owner_completion_state",
                                    return_value=TERMINAL.CompletionState("pending", "completion-marker-absent")), \
                 mock.patch.object(dispatch_supervision, "materialize", return_value=[]), \
                 mock.patch.object(JOIN.time, "monotonic", side_effect=fake_monotonic), \
                 mock.patch.object(JOIN.time, "sleep"):
                JOIN._join_snapshot(
                    jobs=jobs, initial=[row], refresh=lambda _attempts: [row],
                    identity={"parent_attempt_id": "att-pending-owner"},
                    interval=0.01, timeout=200.0, liveness_command=None,
                    liveness_probe_timeout=1.0, env=None, recovery=None,
                    observation_jobs=jobs, settlement=settlement,
                )
        # Consecutive calls: gaps must be non-decreasing and eventually
        # widen past the original fixed 2s throttle (capped at 60s).
        # Each loop iteration burns a few extra clock ticks on bookkeeping
        # (elapsed/notice-throttle/outer-timeout reads) beyond the interval
        # check itself, so an observed gap runs a little over the nominal
        # interval -- real behavior, not drift to paper over with an exact
        # equality. The bounds below only absorb that per-iteration slack.
        gaps = [b - a for a, b in zip(settlement_call_times, settlement_call_times[1:])]
        self.assertGreaterEqual(len(gaps), 4, gaps)
        # Cached registry-generation observations add a small fixed number of
        # clock reads per checkpoint, so the 60s cap can move by one fake-clock
        # tick while the retry interval itself remains capped and monotone.
        self.assertTrue(all(later + 1.0 >= earlier
                            for earlier, later in zip(gaps, gaps[1:])), gaps)
        self.assertGreater(max(gaps), 2.0, gaps)
        self.assertLessEqual(max(gaps), 65.0, gaps)

    def test_registry_change_resets_backoff_to_two_seconds(self):
        row = self._pending_row()
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text("v1\n", encoding="utf-8")
            settlement_call_times = []
            clock = {"t": 0.0}

            def fake_monotonic():
                clock["t"] += 0.5
                return clock["t"]

            def settlement(child_row, _previous=None):
                settlement_call_times.append(clock["t"])
                if len(settlement_call_times) == 3:
                    # Real content/mtime change -- a fresh stat() key.
                    jobs.write_text("v2\n", encoding="utf-8")
                return {"attempt_id": child_row.attempt_id, "closed": False,
                        "reason": "same-every-time"}

            with mock.patch.object(TERMINAL, "owner_completion_state",
                                    return_value=TERMINAL.CompletionState("pending", "completion-marker-absent")), \
                 mock.patch.object(dispatch_supervision, "materialize", return_value=[]), \
                 mock.patch.object(JOIN.time, "monotonic", side_effect=fake_monotonic), \
                 mock.patch.object(JOIN.time, "sleep"):
                JOIN._join_snapshot(
                    jobs=jobs, initial=[row], refresh=lambda _attempts: [row],
                    identity={"parent_attempt_id": "att-pending-owner"},
                    interval=0.01, timeout=60.0, liveness_command=None,
                    liveness_probe_timeout=1.0, env=None, recovery=None,
                    observation_jobs=jobs, settlement=settlement,
                )
        gaps = [b - a for a, b in zip(settlement_call_times, settlement_call_times[1:])]
        # gaps[0] is call1->call2 (already backed off past 2s); the registry
        # write during call 3 (index 2) is the stat() this loop reads before
        # deciding call 4's interval, so gaps[2] (call3->call4) is the first
        # gap back down near the 2s target again -- and gaps[3] must have
        # resumed backing off from there (not stayed reset). Generation checks
        # add bounded fake-clock slack at each checkpoint.
        self.assertGreaterEqual(len(gaps), 4, gaps)
        self.assertGreater(gaps[0], 2.0, gaps)
        self.assertLess(gaps[2], gaps[1], gaps)
        self.assertAlmostEqual(gaps[2], 2.5, delta=2.0)
        self.assertGreater(gaps[3], gaps[2], gaps)


def sent_followups(receipt, jobs):
    """Every wording a matcher that goes by the text accepts, the current one first (`COMPLETION_MATCH_VARIANTS`)."""
    import notice_text
    return JOIN.with_sent_wordings(JOIN.completion_followup_text(receipt, jobs=str(jobs), lang=lang, **options)
                                   for lang in notice_text.languages() for options in JOIN.COMPLETION_MATCH_VARIANTS)


class WorkContinuationReceiptTest(unittest.TestCase):
    def setUp(self):
        from route_identity import route_hash, route_id_from_hash
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "route.json"
        self.jobs = Path(self.tmp.name) / "jobs.log"
        self.route = {"work_request":{"text":"task","owner_harness":"codex"}}
        self.route["route_hash"] = route_hash(self.route)
        self.route["route_id"] = route_id_from_hash(self.route["route_hash"])
        self.path.write_text(json.dumps(self.route))

    def record(self, aid, kind="frame", depth="1"):
        return row("done",aid,"parent","task",process_metadata={"dispatch_depth":depth,
            "worker_type":kind,"route_file":str(self.path),"route_id":self.route["route_id"],
            "route_hash":self.route["route_hash"]})

    def render(self, actions):
        return JOIN.completion_followup_text({"children":[{"attempt_id":aid,"required_action":action}
            for aid,action in actions]},jobs=str(self.jobs))

    def test_two_frame_receipts_return_one_existing_work_handle_even_on_failure(self):
        self.jobs.write_text(self.record("first")+self.record("second"))
        text = self.render([("first","advance-completed"),("second","inspect-done-failure")])
        self.assertEqual(text.count("capability-route.py start"),1,text)
        self.assertIn(str(self.path),text)
        self.assertNotIn("preflight.sh harvest",text)

    def test_closed_owner_success_has_no_additional_command_obligation(self):
        self.jobs.write_text(self.record("owner",kind="owner").replace("worker_type=owner", "workflow_completion=runtime-v1,worker_type=owner"))
        text = self.render([("owner","advance-completed")])
        self.assertNotIn("capability-route.py start",text)
        self.assertNotIn("preflight.sh harvest",text)
        self.assertIn("Owner finished; no harvest.",text)
        self.assertNotIn("advance the route",text)

    def test_parked_owner_followup_says_paused_and_keeps_start_handle(self):
        self.jobs.write_text(self.record("owner",kind="owner").replace(
            "worker_type=owner","note=dead-worker-blocked,worker_type=owner"))
        parked = {"gate":"full-run-authorization","status":"blocked"}
        with mock.patch("dispatch_replacement.owner_parked_gate",return_value=parked):
            text = self.render([("owner","inspect-done-failure")])
        self.assertIn("paused at human gate full-run-authorization",text)
        self.assertIn("this is not a failure",text)
        self.assertEqual(text.count("capability-route.py start"),1,text)
        self.assertNotIn("preflight.sh harvest",text)
        with mock.patch("dispatch_replacement.owner_parked_gate",return_value=None):
            text = self.render([("owner","inspect-done-failure")])
        self.assertNotIn("paused at human gate",text)

    def owner_completion(self, note, **metadata):
        aid = unique_attempt_id("att-owner")
        worktree = self.path.parent / "worktree"
        worktree.mkdir(exist_ok=True)
        self.jobs.write_text(row("done", aid, "parent", "task", note, process_metadata={
            "dispatch_depth": "1", "worker_type": "owner", "route_file": str(self.path),
            "route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
            "launch_started": "1", **metadata,
        }).replace("\t/wt\t", f"\t{worktree}\t"))
        return {"job_registry": str(self.jobs), "children": [{
            "attempt_id": aid, "required_action": "inspect-done-failure",
        }]}

    def test_unanswered_blocked_owner_notice_offers_the_same_correction_across_adapters(self):
        from dispatch_session_sweep import delivery_context
        from parent_next_directive import correction_command

        root = self.path.parent
        reports = root / "reports"
        reports.mkdir()
        report = reports / "owner-report.md"
        report.write_text("The person must choose the policy.\n")
        log = root / "owner.jsonl"
        log.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message",
            "text": f"artifact: {report}\nverdict: BLOCKED\nblocker: Choose the policy."}}) + "\n"
            + json.dumps({"type": "turn.completed"}) + "\n")
        receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked",
                                        artifact_root=str(reports), log_file=str(log))
        codex = load_supervisor("codex-managed-gateway")
        claude = load_supervisor("claude-session-supervisor")
        followup = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
        command = correction_command(receipt["children"][0]["attempt_id"], self.jobs, agent_home=HERE.parent)
        surfaces = {
            "codex": codex.ManagedGateway._context_params("parent", receipt, "delivery-test")[
                "additionalContext"]["hearting-completion"]["value"],
            "claude": claude.completion_prompt(receipt, jobs=str(self.jobs)),
            "opencode": delivery_context([(root, [{"receipt": receipt}])]),
        }
        for harness, notice in surfaces.items():
            with self.subTest(harness=harness):
                self.assertIn(followup, notice)
                self.assertIn(str(report), notice)
                self.assertIn("ask the person only what they must decide", notice)
                self.assertIn(command + " --message-file <answer file>", notice)
                self.assertLess(notice.index(str(report)), notice.index("ask the person only what they must decide"))
                self.assertNotIn("Continue the existing work with its exact handle:", notice)
                self.assertNotIn("capability-route.py start", notice)

    def test_blocked_owner_delivered_body_without_blocker_line_stays_a_match_variant(self):
        # Delivery recovery matches an already-sent body against
        # COMPLETION_MATCH_VARIANTS. A BLOCKED owner's delivered body (the
        # blocked_owner_followup text) predates the blocker line added for
        # depth-2 children; the line must not push that body out of the
        # variants, or recovery cannot recognize it (duplicate injection,
        # an ACKed queue entry never reclaimed).
        root = self.path.parent
        reports = root / "reports"
        reports.mkdir(exist_ok=True)
        report = reports / "owner-report.md"
        report.write_text("The person must choose the policy.\n")
        log = root / "owner.jsonl"
        log.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message",
            "text": f"artifact: {report}\nverdict: BLOCKED\nblocker: Choose the policy."}}) + "\n"
            + json.dumps({"type": "turn.completed"}) + "\n")
        receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked",
                                        artifact_root=str(reports), log_file=str(log))
        delivered = JOIN._completion_work_followup(receipt, jobs=str(self.jobs))
        self.assertNotIn("Blocker reported by", delivered)
        variants = sent_followups(receipt, self.jobs)
        self.assertIn(delivered, variants)
        self.assertEqual(variants[0], delivered)
        # Answered (a correction is retained): the delivered unanswered body
        # still matches through the ignore_answer variant, and the answered
        # current body carries no blocker line either.
        with mock.patch("dispatch_replacement._retained_corrections", return_value=[{"text": "Proceed."}]):
            answered_current = JOIN._completion_work_followup(receipt, jobs=str(self.jobs))
            answered_variants = sent_followups(receipt, self.jobs)
        self.assertNotIn("Blocker reported by", answered_variants[0])
        self.assertIn(answered_current, answered_variants)
        self.assertIn(delivered, answered_variants)

    def test_a_blocked_owner_notice_sent_with_the_earlier_sentence_is_not_sent_again(self):
        # Delivery matches already-sent bytes. The earlier releases' sentence is frozen here:
        # each delivery matcher must still hold the body they sent, answered or not.
        import codex_queue_delivery, dispatch_pending_delivery as pending, dispatch_session_sweep as sweep
        sent_line = "Get the person's answer, put it in a file, and run correction_command."
        line = "Answer or unblock it; ask the person only what they must decide. Run:"
        root, session = self.jobs.parent, "ses-blocked"
        receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked")
        aid = receipt["children"][0]["attempt_id"]
        record = pending.create(
            root, recipient_kind="opencode-turn", recipient_key=session, delivery_id="delivery-" + "a" * 32,
            session_generation="1", session_generation_supported="1", attempt_ids=[aid],
            parent_attempt_id="att-parent", route_id=self.route["route_id"], route_node="_owner",
            receipt=receipt, receipt_digest=pending._canonical_receipt_digest(receipt),
            row_revisions={aid: "revision"})
        record = pending.claim(root, session, record["delivery_id"], claim_owner="carrier",
                               lease_seconds=30, require_generation_proof=False, jobs=self.jobs)
        view = sweep.carrier_view(root, record, session,
                                  pending.received_ack_identity(record, session, record["delivery_id"]))
        # What the earlier release put on each carrier, before anyone answered.
        single = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
        self.assertIn("\n" + line + "\n", single)
        batch = codex_queue_delivery.native_batch_unit_body(root, session, [view])
        history = sweep.delivery_context([(root, [view])])
        single, batch, history = (text.replace(line, sent_line) for text in (single, batch, history))
        for text in (single, batch, history):
            self.assertIn(sent_line, text)
        messages = [{"info": {"sessionID": session, "role": "user"}, "parts": [{"type": "text", "text": history}]}]
        for answered in (False, True):
            kept = [{"text": "Proceed."}] if answered else []
            with self.subTest(answered=answered), \
                 mock.patch("dispatch_replacement._retained_corrections", return_value=kept):
                current = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
                self.assertEqual(line in current, not answered)
                variants = sent_followups(receipt, self.jobs)
                self.assertEqual(variants[0], current)
                self.assertIn(single, variants)
                self.assertTrue(codex_queue_delivery.wholly_ours(
                    root, session, codex_queue_delivery.native_client_message_id(session, [record["delivery_id"]], batch=True),
                    [{"type": "text", "text": batch}]))
                self.assertEqual(
                    [item["text"] for item in sweep._opencode_delivery_expectations(
                        [root], "opencode-turn", session, messages)], [history])

    def test_the_earlier_sentence_is_matched_together_with_another_languages_first_line(self):
        sent_line = "Get the person's answer, put it in a file, and run correction_command."
        line = "Answer or unblock it; ask the person only what they must decide. Run:"
        receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked")
        done = unique_attempt_id("att-done")
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(row("done", done, "parent", "other", "completed-marker", process_metadata={
                "dispatch_depth": "1", "worker_type": "owner", "workflow_completion": "runtime-v1",
                "owner_route_file": str(self.path)}))
        receipt["children"].append({"attempt_id": done, "required_action": "advance-completed"})
        for sent, read in (("ko", "en"), ("en", "ko")):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": sent}):
                shipped = JOIN.completion_followup_text(receipt, jobs=str(self.jobs)).replace(line, sent_line)
                self.assertIn(sent_line, shipped)
                self.assertIn(JOIN.runtime_v1_followup_prefix(False), shipped)
            for answered in (False, True):
                kept = [{"text": "Proceed."}] if answered else []
                with self.subTest(sent=sent, read=read, answered=answered), \
                     mock.patch.dict(os.environ, {"FLEET_NOW_LANG": read}), \
                     mock.patch("dispatch_replacement._retained_corrections", return_value=kept):
                    self.assertNotIn(shipped.splitlines()[-1],
                                     JOIN.completion_followup_text(receipt, jobs=str(self.jobs)))
                    self.assertIn(shipped, sent_followups(receipt, self.jobs))

    def test_mixed_blocked_owner_receipt_delivered_body_stays_a_match_variant(self):
        # The suppression above is per child: a sibling BLOCKED frame in the
        # same receipt still contributes its blocker line. The legacy variant
        # omits the blocked-owner body and the current/ignore_answer variants
        # prepend the sibling's line, so the body main delivered before the
        # blocker line existed matches no variant (duplicate injection, an
        # ACKed queue entry never reclaimed). The suppression must therefore
        # be receipt-wide: one dead-worker-blocked owner suppresses every
        # child's blocker line in every variant, answered or not.
        from route_identity import route_hash, route_id_from_hash

        root = self.path.parent
        reports = root / "reports"
        reports.mkdir(exist_ok=True)
        report = reports / "owner-report.md"
        report.write_text("The person must choose the policy.\n")
        log = root / "owner.jsonl"
        log.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message",
            "text": f"artifact: {report}\nverdict: BLOCKED\nblocker: Choose the policy."}}) + "\n"
            + json.dumps({"type": "turn.completed"}) + "\n")
        owner_receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked",
                                              artifact_root=str(reports), log_file=str(log))
        frame_route = {"work_request": {"text": "frame task", "owner_harness": "codex"}}
        frame_route["route_hash"] = route_hash(frame_route)
        frame_route["route_id"] = route_id_from_hash(frame_route["route_hash"])
        frame_path = root / "frame-route.json"
        frame_path.write_text(json.dumps(frame_route))
        frame_report = reports / "frame-report.md"
        frame_report.write_text("The frame policy is missing.\n")
        frame_log = root / "frame.jsonl"
        frame_log.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message",
            "text": f"artifact: {frame_report}\nverdict: BLOCKED\nblocker: Frame policy missing."}}) + "\n"
            + json.dumps({"type": "turn.completed"}) + "\n")
        frame_aid = unique_attempt_id("att-frame")
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(row("done", frame_aid, "parent", "task", "dead-worker-blocked",
                process_metadata={
                    "dispatch_depth": "1", "worker_type": "frame", "route_file": str(frame_path),
                    "route_id": frame_route["route_id"], "route_hash": frame_route["route_hash"],
                    "launch_started": "1", "failure_class": "blocked",
                    "artifact_root": str(reports), "log_file": str(frame_log),
                }))
        receipt = {"job_registry": str(self.jobs), "children": [
            owner_receipt["children"][0],
            {"attempt_id": frame_aid, "required_action": "inspect-done-failure"},
        ]}
        # The pre-blocker-line body (base 325616be6 rendered no blocker line,
        # and _completion_work_followup is unchanged since): the blocked-owner
        # text followed by the frame sibling's generic handle.
        delivered = JOIN._completion_work_followup(receipt, jobs=str(self.jobs))
        self.assertNotIn("Blocker reported by", delivered)
        self.assertIn("ended BLOCKED", delivered)
        variants = sent_followups(receipt, self.jobs)
        self.assertIn(delivered, variants)
        self.assertNotIn("Blocker reported by", "\n".join(variants))
        # Answered (a correction is retained): the delivered body must still
        # match, through the ignore_answer variant, both with and without it.
        with mock.patch("dispatch_replacement._retained_corrections", return_value=[{"text": "Proceed."}]):
            answered_variants = sent_followups(receipt, self.jobs)
        self.assertIn(delivered, answered_variants)
        self.assertNotIn("Blocker reported by", "\n".join(answered_variants))

    def test_runtime_exit_and_capacity_notices_keep_the_original_start_text(self):
        from parent_next_directive import resume_command
        expected = (
            "Continue the existing work with its exact handle:\n"
            + resume_command(self.path, self.jobs, agent_home=HERE.parent)
            + "\nThis reuses registered attempts and the shared outcome/cleanup controller. "
              "It returns the current frame results and whether a native user question is ready. "
              "Use those exact results; another cycle's artifact cannot replace a failed frame. "
              "No replacement launch or manual workflow/cycle finalization is implied."
        )
        for note, failure_class in (("dead-runtime-exit", "runtime"), ("dead-capacity", "capacity")):
            with self.subTest(note=note):
                receipt = self.owner_completion(note, failure_class=failure_class)
                self.assertEqual(JOIN.completion_followup_text(receipt, jobs=str(self.jobs)), expected)

        # The same old body may still be present in an already delivered BLOCKED notice.
        receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked")
        self.assertEqual(JOIN.completion_followup_text(
            receipt, jobs=str(self.jobs), include_provider_failure=False), expected)

    def test_answered_blocked_owner_notice_does_not_ask_again(self):
        receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked")
        with mock.patch("dispatch_replacement._retained_corrections", return_value=[{"text": "Proceed."}]):
            text = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
        self.assertIn("capability-route.py start", text)
        self.assertNotIn("ask the person only what they must decide", text)
        self.assertNotIn("--message-file", text)

    def test_blocked_owner_with_missing_log_uses_exact_inspection(self):
        log = self.path.parent / "missing.jsonl"
        receipt = self.owner_completion("dead-worker-blocked", failure_class="blocked", log_file=str(log))
        text = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
        aid = receipt["children"][0]["attempt_id"]
        self.assertNotIn(str(log), text)
        self.assertIn(JOIN.completion_harvest_command(aid, "inspect-done-failure", jobs=str(self.jobs)), text)
        self.assertIn("ask the person only what they must decide", text)

    def test_depth_two_and_corrupt_context_keep_exact_inspection_fallback(self):
        self.jobs.write_text(self.record("stage",kind="stage",depth="2"))
        text = self.render([("stage","inspect-done-failure")])
        self.assertIn("--attempt stage",text)
        self.assertNotIn("capability-route.py start",text)
        self.jobs.write_text(self.record("first"))
        for mutation in ({"route_hash":"sha256:changed"},{"route_id":"rt-other"},{"work_request":None}):
            self.path.write_text(json.dumps({**self.route,**mutation}))
            text = self.render([("first","inspect-done-failure")])
            self.assertNotIn("capability-route.py start",text)
            self.assertIn("--attempt first",text)


class NextReadyReceiptTest(unittest.TestCase):
    """An owner's finished depth-2 stage row names the exact next start; any doubt leaves the old text."""

    BASE = "(no harvest command; advance the route)"

    def setUp(self):
        from route_identity import route_hash, route_id_from_hash
        import dispatch_stage_advance as SA
        self.SA = SA
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.path = base / "route.json"
        self.jobs = base / "jobs.log"
        nodes = [
            {"id": "plan", "kind": "pipeline-stage", "depends_on": [], "outputs": ["plan.md"], "dispatch_depth": 2},
            {"id": "plan-check", "kind": "review-worker", "depends_on": ["plan"], "outputs": ["r.md"], "dispatch_depth": 2},
            {"id": "report", "kind": "capability-owner", "unit": "_kernel/owner", "terminal": True,
             "depends_on": ["plan-check"], "outputs": ["final_report.md"], "dispatch_depth": 1},
        ]
        self.route = {"nodes": nodes, "human_gates": []}
        self.route["route_hash"] = route_hash(self.route)
        self.route["route_id"] = route_id_from_hash(self.route["route_hash"])
        self.path.write_text(json.dumps(self.route))
        self.marker_dir = SA.ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs)

    def stage_row(self, aid, node, kind="stage", **override):
        meta = {"dispatch_depth": "2", "worker_type": kind, "route_file": str(self.path), "route_node": node,
                "route_id": self.route["route_id"], "route_hash": self.route["route_hash"], **override}
        return row("done", aid, "owner", "task", process_metadata=meta)

    def render(self, jobs=None):
        receipt = {"children": [{"attempt_id": "stage-1", "required_action": "advance-completed"}]}
        return JOIN.completion_followup_text(receipt, jobs=str(self.jobs if jobs is None else jobs))

    def old_text(self):
        with mock.patch.object(JOIN, "_next_ready_start_lines", return_value=[]):
            return self.render()

    def finish_plan(self):
        self.jobs.write_text(self.stage_row("stage-1", "plan"))
        self.marker_dir.mkdir(parents=True, exist_ok=True)
        (self.marker_dir / "plan.json").write_text("{}")

    def test_a_continuable_group_gap_shows_one_start_line_instead_of_its_inspection(self):
        # The three supervisors render this one text. The group start's own discovery
        # (`discover_unstarted_partial_group`) decides; the notice only names its start.
        from route_identity import route_hash, route_id_from_hash
        group = [{"id": leg, "kind": "review-worker", "depends_on": ["plan"], "outputs": [leg + ".md"],
                  "dispatch_depth": 2, "parallel_group": "review", "parallel_leg_index": index,
                  "parallel_leg_count": 2, "perspective": leg} for index, leg in enumerate(("review-a", "review-b"))]
        route = {"nodes": [*self.route["nodes"], *group], "human_gates": []}
        route["route_hash"] = route_hash(route)
        route["route_id"] = route_id_from_hash(route["route_hash"])
        self.path.write_text(json.dumps(route))
        self.route = route
        member = {"batch_group": "review", "batch_manifest_sha256": "sha256:" + "1" * 64}
        self.jobs.write_text(self.stage_row("peer", "review-a", note="completed-marker", **member)
                             + self.stage_row("gap", "review-b", note="dead-launch-exit-70", **member))
        receipt = {"children": [{"attempt_id": "peer", "required_action": "advance-completed"},
                                {"attempt_id": "gap", "required_action": "inspect-done-failure"}]}
        if "_join_dispatch_batch" not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                "_join_dispatch_batch", HERE / "dispatch-batch.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules["_join_dispatch_batch"] = module
            self.addCleanup(sys.modules.pop, "_join_dispatch_batch", None)
        batch = sys.modules["_join_dispatch_batch"]

        def render(discovered, *, sealed=None, refusal=None):
            with mock.patch.object(batch, "discover_unstarted_partial_group",
                                   side_effect=refusal, return_value=discovered) as discover, \
                    mock.patch.object(batch, "partial_gap_lineage", return_value={"seal": sealed}):
                text = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
            return text, discover

        text, discover = render((None, {"gap_leg_id": "review-b"}))
        discover.assert_called_once()  # once for the group, not once per child
        starts = [line for line in text.splitlines() if line.startswith("Next ready")]
        self.assertEqual(len(starts), 1, text)
        prefix = "Next ready (continues only the leg that ended without a result; passed peers are kept): "
        self.assertTrue(starts[0].startswith(prefix), text)
        argv = shlex.split(starts[0][len(prefix):])
        self.assertEqual(argv[2:], ["--route", str(self.path), "--node", "review-b", "--start"])
        self.assertNotIn("observed-status", text)
        # A peer still settling, or a successor already sealed: the ordinary lines stay.
        for kwargs in ({"refusal": batch.BatchError("partial-continuation-peer-unsettled")},
                       {"sealed": {"replacement_attempt_id": "att-next"}}):
            with self.subTest(**{key: str(value) for key, value in kwargs.items()}):
                text, _discover = render((None, {"gap_leg_id": "review-b"}), **kwargs)
                self.assertNotIn("--node review-b --start", text)
                self.assertIn("observed-status", text)
                self.assertIn("--attempt gap", text)

    def test_the_finished_plan_row_names_the_exact_plan_check_start(self):
        self.finish_plan()
        text = self.render()
        self.assertIn(self.BASE + "\nNext ready: python3 ", text)
        line = next(l for l in text.splitlines() if l.startswith("Next ready:"))
        argv = shlex.split(line[len("Next ready: "):])
        self.assertEqual(Path(argv[1]).name, "stage-dispatch-fallback.py")
        self.assertEqual(argv[2:], ["--route", str(self.path), "--node", "plan-check", "--start"])
        help_text = subprocess.run([sys.executable, argv[1], "--help"], text=True, capture_output=True).stdout
        for flag in ("--route", "--node", "--start"):
            self.assertIn(flag, help_text)
        self.assertTrue(text.startswith(self.old_text().split(self.BASE)[0] + self.BASE))
        self.assertTrue(text.endswith("This receipt creates no new approval step."))

    def test_a_finished_stage_with_no_verification_after_it_hands_the_owner_its_checks(self):
        # RV-1029: with no qa/test stage after it, a producing stage's handed-over checks reach the owner
        # in the same completion receipt; with one after it, the verification stage receives them.
        output = Path(self.tmp.name) / "cycle" / "artifacts"
        (output / "dev_logs").mkdir(parents=True)
        (output / "dev_logs" / "step_01.md").write_text(
            "handed-over: `pytest -k socket` (reason: loopback bind EPERM)\n", encoding="utf-8")
        from route_identity import route_hash, route_id_from_hash

        def reseal():
            for key in ("route_hash", "route_id"):
                self.route.pop(key, None)
            self.route["route_hash"] = route_hash(self.route)
            self.route["route_id"] = route_id_from_hash(self.route["route_hash"])
            self.path.write_text(json.dumps(self.route))
            self.marker_dir = self.SA.ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs)
            self.finish_plan()

        self.route["nodes"][0].update({"unit": "dev/backend", "outputs": ["source-diff", "dev_logs/**"]})
        reseal()
        with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_OUTPUT_DIR": str(output)}):
            text = self.render()
            self.assertIn("\nHanded over to you by plan (no verification stage follows it): run each under the "
                          "verification runner before you settle the leg; one your environment cannot run "
                          "either stays unverified in your final report, not PASS.\n"
                          "- `pytest -k socket` (reason: loopback bind EPERM) [dev_logs/step_01.md]\n", text)
            self.assertLess(text.index("Next ready:"), text.index("Handed over to you"))
            self.route["nodes"][1]["unit"] = "qa/test"
            reseal()
            text = self.render()
            self.assertIn("Next ready:", text)
            self.assertNotIn("Handed over to you", text)

    def test_an_owner_run_terminal_node_is_named_without_a_command(self):
        self.finish_plan()
        (self.marker_dir / "plan-check.json").write_text("{}")
        self.assertIn(self.BASE + "\nNext ready: run report yourself (per your Route steps).\n", self.render())

    def test_any_doubt_leaves_the_receipt_exactly_as_before(self):
        self.finish_plan()
        old = self.old_text()
        self.assertNotIn("Next ready", old)
        cases = {
            "corrupt route": lambda: self.path.write_text("{not json"),
            "hash mismatch": lambda: self.path.write_text(json.dumps({**self.route, "route_hash": "sha256:other"})),
            "id mismatch": lambda: self.path.write_text(json.dumps({**self.route, "route_id": "rt-other"})),
            "row without route metadata": lambda: self.jobs.write_text(self.stage_row("stage-1", "plan", route_file="")),
            "owner row": lambda: self.jobs.write_text(self.stage_row("stage-1", "plan", kind="owner")),
            "depth one row": lambda: self.jobs.write_text(self.stage_row("stage-1", "plan", dispatch_depth="1")),
            "every node started": lambda: self.jobs.write_text(
                self.stage_row("stage-1", "plan") + self.stage_row("stage-2", "plan-check") + self.stage_row("stage-3", "report")),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.finish_plan()
                mutate()
                self.assertEqual(self.render(), old)
        with self.subTest("no jobs"):
            self.assertEqual(self.render(jobs=""), JOIN.completion_followup_text(
                {"children": [{"attempt_id": "stage-1", "required_action": "advance-completed"}]},
                jobs=""))
            self.assertNotIn("Next ready", self.render(jobs=""))

    def test_a_harvest_command_row_keeps_the_existing_branch(self):
        self.jobs.write_text(self.stage_row("stage-1", "plan"))
        receipt = {"children": [{"attempt_id": "stage-1", "required_action": "inspect-done-failure"}]}
        text = JOIN.completion_followup_text(receipt, jobs=str(self.jobs))
        self.assertIn("--attempt stage-1", text)
        self.assertNotIn("Next ready", text)


class CompletionProjectionBoundaryTest(unittest.TestCase):
    def test_projection_defers_once_without_sleep_or_internal_retry(self):
        with mock.patch.object(JOIN, "receipt_with_delivery_observability", side_effect=JOIN.CompletionDeferred("termination-pending")) as observe, \
             mock.patch.object(JOIN.time, "sleep") as sleep:
            with self.assertRaises(JOIN.CompletionDeferred):
                JOIN.wait_for_delivery_projection({}, jobs=Path("/unused"))
        observe.assert_called_once()
        sleep.assert_not_called()

    def test_current_blocked_completion_keeps_inspection_without_a_receipt_prefix(self):
        state = JOIN.CurrentDeliveryState(None, "", "", "", "done", "PASS", True, 0, False,
            completion_proven=True, workflow_complete=False, workflow_state="blocked",
            workflow_reason="completion-attempt-not-current")
        self.assertEqual(JOIN.delivery_classification(state), "attention")
        self.assertEqual(JOIN.delivery_required_action(state), "inspect-recovery")
        with mock.patch.object(JOIN, "current_delivery_state", return_value=state):
            receipt = JOIN.receipt_with_delivery_observability({"children": [{"attempt_id": "att-owner"}]}, jobs=Path("/unused"))
        self.assertEqual(receipt["children"][0]["reason"], "closure-blocked:completion-attempt-not-current")
        self.assertEqual(receipt["children"][0]["required_action"], "inspect-recovery")


class AcknowledgedCompletionRecoveryTest(unittest.TestCase):
    def test_recovers_only_the_same_acked_receipt_and_current_child_binding(self):
        import dispatch_pending_delivery as pending

        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text("fixture\n")
            attempt = "att-child"
            revision = "row-revision-1"
            receipt = {"schema_version": 2, "state": "ready",
                "parent_attempt_id": "parent-session-digest", "job_registry": str(jobs),
                "children": [{"attempt_id": attempt, "status": "done", "readiness": "ready",
                    "reason": "registry-closed", "required_action": "advance-completed",
                    "harness": "codex"}]}
            meta = {"delivery_intent": "1", "parent_sid": "thread-parent",
                "parent_completion_delivery": "codex-native-queue",
                "delivery_id": "delivery-exact", "delivery_receipt_digest": "sha256:exact",
                "delivery_row_revision": revision, "delivery_recipient_kind": "codex-native-queue",
                "attempt_id": attempt}
            row = SimpleNamespace(status="done", metadata=meta)
            record = {"state": "acked", "recipient_kind": "codex-native-queue",
                "attempt_ids": [attempt], "receipt_digest": "sha256:exact",
                "row_revisions": {attempt: revision}, "receipt": receipt, "acked_by":
                "codex-native-prompt:thread-parent"}
            identity = {"delivery_id": "delivery-exact", "route_id": "rt-exact",
                "route_node": "execute", "parent_attempt_id": "parent-attempt",
                "row_revisions": {attempt: revision}}
            with mock.patch.object(JOIN, "current_attempt_row", return_value=row), \
                 mock.patch.object(JOIN, "pending_record_identity",
                                   return_value=("rt-exact", "execute", "parent-attempt")), \
                 mock.patch("dispatch_seat_handover.effective_parent", return_value="thread-parent"), \
                 split_patch("dispatch_contract.terminal_conflict_pending", return_value=False), \
                 mock.patch.object(pending, "read", return_value=record), \
                 mock.patch.object(pending, "received_ack_identity", return_value=identity):
                self.assertEqual(JOIN.recover_acknowledged_batch_outcome(
                    jobs, {attempt}, recipient_sid="thread-parent",
                    parent_attempt_id="parent-session-digest",
                    parent_completion_delivery="codex-native-queue"), receipt)

                record["state"] = "pending"
                record["acked_by"] = None
                self.assertEqual(JOIN.current_batch_receipt_projection(
                    jobs, {attempt}, recipient_sid="thread-parent",
                    parent_attempt_id="parent-session-digest",
                    parent_completion_delivery="codex-native-queue"), receipt)
                self.assertIsNone(JOIN.recover_acknowledged_batch_outcome(
                    jobs, {attempt}, recipient_sid="thread-parent",
                    parent_attempt_id="parent-session-digest",
                    parent_completion_delivery="codex-native-queue"))

                record["row_revisions"] = {attempt: "stale-revision"}
                self.assertIsNone(JOIN.current_batch_receipt_projection(
                    jobs, {attempt}, recipient_sid="thread-parent",
                    parent_attempt_id="parent-session-digest",
                    parent_completion_delivery="codex-native-queue"))


class CachedBatchDeliveryStateTest(unittest.TestCase):
    """A cached outcome is judged by the exact per-child ledger it owes."""

    ATTEMPT = "att-cached"
    REVISION = "row-revision-1"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("fixture\n")
        self.meta = {"delivery_intent": "1", "parent_sid": "thread-parent",
            "parent_completion_delivery": "codex-native-queue",
            "delivery_id": "delivery-" + "c" * 32, "delivery_receipt_digest": "sha256:exact",
            "delivery_row_revision": self.REVISION, "attempt_id": self.ATTEMPT}
        self.row = SimpleNamespace(status="done", metadata=self.meta)
        child = {"attempt_id": self.ATTEMPT, "status": "done", "readiness": "ready",
                 "reason": "registry-closed", "required_action": "advance-completed",
                 "harness": "codex"}
        self.cached = {"schema_version": 2, "state": "ready",
            "parent_attempt_id": "parent-session-digest", "job_registry": str(self.jobs),
            "children": [child], "delivery_timing": {"join_completed_ns": 1}}
        # The legacy terminal writer kept scope out of the body and omitted
        # the child reason the observer's normalized outcome carries.
        legacy_child = {key: value for key, value in child.items() if key != "reason"}
        self.record = {"state": "pending", "recipient_kind": "codex-native-queue",
            "attempt_ids": [self.ATTEMPT], "receipt_digest": "sha256:exact",
            "row_revisions": {self.ATTEMPT: self.REVISION}, "acked_by": None,
            "receipt": {"schema_version": 2, "state": "delivered", "job_registry": "",
                        "parent_attempt_id": "", "children": [legacy_child]}}
        identity = {"delivery_id": self.meta["delivery_id"], "route_id": "rt-exact",
            "route_node": "execute", "parent_attempt_id": "parent-attempt",
            "row_revisions": {self.ATTEMPT: self.REVISION}}
        import dispatch_pending_delivery as pending
        self.pending = pending
        for patcher in (
                mock.patch.object(JOIN, "current_attempt_row", side_effect=lambda *a, **k: self.row),
                mock.patch.object(JOIN, "pending_record_identity",
                                  return_value=("rt-exact", "execute", "parent-attempt")),
                mock.patch("dispatch_seat_handover.effective_parent", return_value="thread-parent"),
                split_patch("dispatch_contract.terminal_conflict_pending", return_value=False),
                mock.patch.object(pending, "read", side_effect=lambda *a, **k: self.record),
                mock.patch.object(pending, "received_ack_identity", return_value=identity)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def state(self, cached=None):
        return JOIN.cached_batch_delivery_state(
            self.jobs, {self.ATTEMPT}, recipient_sid="thread-parent",
            parent_attempt_id="parent-session-digest",
            parent_completion_delivery="codex-native-queue",
            cached=self.cached if cached is None else cached)

    def test_shape_only_difference_is_the_same_open_delivery(self):
        current = JOIN.current_batch_receipt_projection(
            self.jobs, {self.ATTEMPT}, recipient_sid="thread-parent",
            parent_attempt_id="parent-session-digest",
            parent_completion_delivery="codex-native-queue")
        # The whole-body digest never matched this legacy record.
        self.assertNotEqual(JOIN.canonical_receipt_digest(current),
                            JOIN.canonical_receipt_digest(self.cached))
        self.assertEqual(self.state(), "current")

    def test_conflicting_shared_field_is_a_different_delivery(self):
        changed = json.loads(json.dumps(self.cached))
        changed["children"][0]["required_action"] = "inspect-done-failure"
        self.assertEqual(self.state(changed), "changed")
        changed = json.loads(json.dumps(self.cached))
        changed["children"][0]["attempt_id"] = "att-other"
        self.assertEqual(self.state(changed), "changed")

    def test_terminal_or_pruned_ledger_resolves_the_cached_outcome(self):
        for terminal in ("rejected", "expired", "acked"):
            with self.subTest(terminal=terminal):
                self.record = {**self.record, "state": terminal}
                self.assertEqual(self.state(), "resolved")
        self.record = None
        record_file = self.pending.record_path(self.root, "thread-parent", self.meta["delivery_id"])
        record_file.parent.mkdir(parents=True)
        self.pending.tombstone_path(record_file).write_text("{}")
        self.assertEqual(self.state(), "resolved")

    def test_missing_record_without_tombstone_is_not_resolution(self):
        # Materialization belongs to the terminal close or reconcile backstop
        # (for example while a runtime-v1 owner completion is still pending).
        self.record = None
        self.assertEqual(self.state(), "unmaterialized")

    def test_row_or_record_identity_drift_is_changed(self):
        self.row = SimpleNamespace(status="open", metadata=self.meta)
        self.assertEqual(self.state(), "changed")
        self.row = SimpleNamespace(status="done", metadata=self.meta)
        self.record = {**self.record, "row_revisions": {self.ATTEMPT: "stale-revision"}}
        self.assertEqual(self.state(), "changed")
        self.record = {**self.record, "row_revisions": {self.ATTEMPT: self.REVISION},
                       "state": "rejected", "receipt_digest": "sha256:other"}
        self.assertEqual(self.state(), "changed")


class MixedBatchDeliveryStateTest(unittest.TestCase):
    """One retired child never settles a batch whose other child still owes."""

    ATTEMPTS = ("att-first", "att-second")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("fixture\n")
        children = [{"attempt_id": attempt, "status": "done", "readiness": "ready",
                     "reason": "registry-closed", "required_action": "advance-completed",
                     "harness": "codex"} for attempt in self.ATTEMPTS]
        self.cached = {"schema_version": 2, "state": "ready",
            "parent_attempt_id": "parent-session-digest", "job_registry": str(self.jobs),
            "children": children}
        self.rows, self.records, identities = {}, {}, {}
        for index, attempt in enumerate(self.ATTEMPTS):
            delivery_id = "delivery-" + str(index) * 32
            self.rows[attempt] = SimpleNamespace(status="done", metadata={
                "delivery_intent": "1", "parent_sid": "thread-parent",
                "parent_completion_delivery": "codex-native-queue", "delivery_id": delivery_id,
                "delivery_receipt_digest": f"sha256:{index}",
                "delivery_row_revision": f"revision-{index}", "attempt_id": attempt})
            self.records[delivery_id] = {"state": "pending",
                "recipient_kind": "codex-native-queue", "attempt_ids": [attempt],
                "receipt_digest": f"sha256:{index}", "row_revisions": {attempt: f"revision-{index}"},
                "acked_by": None, "receipt": dict(self.cached)}
            identities[delivery_id] = {"delivery_id": delivery_id, "route_id": "rt-exact",
                "route_node": "execute", "parent_attempt_id": "parent-attempt",
                "row_revisions": {attempt: f"revision-{index}"}}
        import dispatch_pending_delivery as pending
        self.pending = pending
        for patcher in (
                mock.patch.object(JOIN, "current_attempt_row",
                                  side_effect=lambda jobs, attempt, **k: self.rows[attempt]),
                mock.patch.object(JOIN, "pending_record_identity",
                                  return_value=("rt-exact", "execute", "parent-attempt")),
                mock.patch("dispatch_seat_handover.effective_parent", return_value="thread-parent"),
                split_patch("dispatch_contract.terminal_conflict_pending", return_value=False),
                mock.patch.object(pending, "read",
                                  side_effect=lambda root, sid, delivery_id: self.records[delivery_id]),
                mock.patch.object(pending, "received_ack_identity",
                                  side_effect=lambda record, sid, delivery_id: identities[delivery_id])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def state(self):
        return JOIN.cached_batch_delivery_state(
            self.jobs, set(self.ATTEMPTS), recipient_sid="thread-parent",
            parent_attempt_id="parent-session-digest",
            parent_completion_delivery="codex-native-queue", cached=self.cached)

    def first(self, **changes):
        delivery_id = "delivery-" + "0" * 32
        if changes.get("state") == "pruned":
            self.records[delivery_id] = None
            record_file = self.pending.record_path(self.root, "thread-parent", delivery_id)
            record_file.parent.mkdir(parents=True, exist_ok=True)
            self.pending.tombstone_path(record_file).write_text("{}")
        else:
            self.records[delivery_id] = {**self.records[delivery_id], **changes}

    def test_both_open_children_are_the_current_batch(self):
        self.assertEqual(self.state(), "current")

    def test_one_retired_child_leaves_the_other_open_delivery_owed(self):
        # The pruned case runs last: its tombstone outlives the record.
        for retired in ("rejected", "expired", "pruned"):
            with self.subTest(retired=retired):
                self.first(state=retired)
                self.assertEqual(self.state(), "partial")

    def test_acked_child_beside_an_open_child_stays_deliverable(self):
        self.first(state="acked", acked_by="codex-native-prompt:thread-parent")
        self.assertEqual(self.state(), "current")

    def test_only_every_child_closed_resolves_the_batch(self):
        self.first(state="rejected")
        second = "delivery-" + "1" * 32
        self.records[second] = {**self.records[second], "state": "acked",
                                "acked_by": "codex-native-prompt:thread-parent"}
        self.assertEqual(self.state(), "resolved")


class ProcessUnverifiableNoticeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs.log"

    def test_short_unverifiable_window_does_not_notice_old_join(self):
        attempt, parent = "att-short-unverifiable", "att-parent"
        namespace = D.process_namespace_identity()
        metadata = {
            "attempt_id": attempt, "pid": "99999999",
            "pid_start": D.process_start_ticks(os.getpid()), "pgid": "99999999",
            "pid_scope": "namespace-local", "pid_ns": "pid:[999999999]",
            "pid_observer_ns": namespace, "harness": "claude",
            "parent_sid": "sess-short-unverifiable",
            "parent_completion_delivery": "claude-parent-runtime",
            "route_id": "rt-short-unverifiable", "route_node": "execute",
            "registered_worker": "1", "worker_type": "stage",
        }
        live_metadata = dict(metadata, pid=str(os.getpid()), pgid=str(os.getpid()),
                             pid_start=D.process_start_ticks(os.getpid()),
                             pid_ns=namespace, pid_observer_ns=namespace)
        live = JOIN.current_children
        self.jobs.write_text(row("open", attempt, parent, "execute",
                                 process_metadata=live_metadata), encoding="utf-8")
        initial = live(self.jobs, parent)
        ready_metadata = dict(metadata, launch_outcome="governed-process-reaped")
        proof = D.QuiescenceProof(
            True, "cancellation-quiescence-proven", attempt, "exact-teardown",
            int(ready_metadata["pgid"]), "empty", "empty", True,
            D._cancellation_quiescence_binding_digest(ready_metadata),
        )
        with patch_split(D, "attempt_governed_process_quiescence",
                               return_value=D.ProcessQuiescence("quiescent", "fixture")), \
             patch_split(D, "prove_attempt_quiescence", return_value=proof):
            cleanup = D._terminal_cleanup_values(ready_metadata)
        self.assertIn("cleanup_receipt_digest", cleanup)

        clock = {"t": 0.0, "phase": 0}
        phase_rows = [
            (0.0, row("open", attempt, parent, "execute", process_metadata=live_metadata)),
            (61.0, row("done", attempt, parent, "execute", process_metadata=ready_metadata)),
            (65.0, row("done", attempt, parent, "execute", process_metadata=ready_metadata)),
            (66.0, row("done", attempt, parent, "execute",
                        process_metadata=dict(ready_metadata, **cleanup))),
        ]
        owner_metadata = {
            "attempt_id": parent, "parent_sid": "sess-short-unverifiable-owner",
            "parent_completion_delivery": "claude-parent-runtime",
            "owner_route_id": "rt-short-unverifiable", "harness": "claude",
        }

        def registry_content(child_line):
            return row("open", parent, "-", "owner", process_metadata=owner_metadata) + child_line

        def refresh(_attempts):
            phase = min(clock["phase"], len(phase_rows) - 1)
            clock["t"], content = phase_rows[phase]
            clock["phase"] += 1
            self.jobs.write_text(registry_content(content), encoding="utf-8")
            return live(self.jobs, parent)

        def sleep(_seconds):
            clock["t"] = 61.0

        context_module = __import__("runtime_observation")
        context = context_module.ObservationContext(max_entries=8)
        identity = {"parent_attempt_id": parent}
        observed_reasons = []
        write_observation = JOIN.write_join_observation

        def record_observation(*args, **kwargs):
            observed_reasons.extend(child["reason"] for child in args[2])
            return write_observation(*args, **kwargs)

        with mock.patch.object(JOIN.time, "monotonic", side_effect=lambda: clock["t"]), \
             mock.patch.object(JOIN.time, "sleep", side_effect=sleep), \
             mock.patch.object(JOIN, "write_join_observation", side_effect=record_observation):
            receipt = JOIN._join_snapshot(
                jobs=self.jobs, initial=initial, refresh=refresh, identity=identity,
                interval=0.01, timeout=100, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=self.jobs, observation_context=context,
            )

        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["children"][0]["reason"], "registry-closed")
        self.assertIn("process-unverifiable", observed_reasons, observed_reasons)
        self.assertIn("registry-closed", observed_reasons, observed_reasons)
        records = list((self.root / "pending-delivery").glob("*/*.json"))
        notices = [json.loads(path.read_text(encoding="utf-8")) for path in records
                   if json.loads(path.read_text(encoding="utf-8")).get("receipt", {}).get("reason")
                   == "process-unverifiable"]
        self.assertEqual(len(notices), 0)

    def test_unverifiable_child_is_noticed_at_30_seconds_and_only_once(self):
        attempt, sibling, parent = "att-long-unverifiable", "att-live-sibling", "att-parent"
        namespace = D.process_namespace_identity()
        owner = row("open", parent, "-", "owner", process_metadata={
            "attempt_id": parent, "parent_sid": "sess-long-unverifiable-owner",
            "parent_completion_delivery": "claude-parent-runtime",
            "owner_route_id": "rt-long-unverifiable", "harness": "claude",
        })
        child_metadata = {
            "pid": "99999999", "pid_start": D.process_start_ticks(os.getpid()),
            "pgid": "99999999", "pid_scope": "namespace-local",
            "pid_ns": "pid:[999999999]", "pid_observer_ns": namespace,
            "launch_outcome": "governed-process-reaped", "harness": "claude",
        }
        live_metadata = dict(child_metadata, pid=str(os.getpid()), pgid=str(os.getpid()),
                             pid_ns=namespace, pid_observer_ns=namespace)
        sibling_metadata = {
            "pid": str(os.getpid()), "pid_start": D.process_start_ticks(os.getpid()),
            "pgid": str(os.getpid()), "pid_scope": "namespace-local",
            "pid_ns": namespace, "pid_observer_ns": namespace,
        }
        # The worker vanished: its row is still open and it left no final
        # runtime envelope, so this is not a normal exit awaiting its receipt.
        child_line = row("open", attempt, parent, "execute", process_metadata=child_metadata)
        live_line = row("open", attempt, parent, "execute", process_metadata=live_metadata)
        sibling_line = row("open", sibling, parent, "sibling", process_metadata=sibling_metadata)
        sibling_done_line = row("done", sibling, parent, "sibling", process_metadata=sibling_metadata)
        self.jobs.write_text(owner + live_line + sibling_line, encoding="utf-8")
        initial = JOIN.current_children(self.jobs, parent)
        clock = {"t": 0.0, "phase": 0}
        ticks = [0.0, 60.9, 61.0, 90.9, 91.0, 122.0, 123.0]
        child_lines = [live_line, live_line, child_line, child_line, child_line, child_line, child_line]
        sibling_lines = [sibling_line, sibling_line, sibling_line, sibling_done_line,
                         sibling_done_line, sibling_done_line, sibling_done_line]
        observation_states = []

        def refresh(_attempts):
            clock["t"] = ticks[min(clock["phase"], len(ticks) - 1)]
            clock["phase"] += 1
            phase = clock["phase"] - 1
            self.jobs.write_text(owner + child_lines[phase] + sibling_lines[phase],
                                 encoding="utf-8")
            return JOIN.current_children(self.jobs, parent)

        def observe(*args, **kwargs):
            result = original_observe(*args, **kwargs)
            value = JOIN.read_join_observation(self.jobs, {"parent_attempt_id": parent}, now=time.time())
            observation_states.append((clock["t"], value.get("state"), value.get("elapsed_seconds")))
            return result

        original_observe = JOIN.write_join_observation
        context = __import__("runtime_observation").ObservationContext(max_entries=8)
        with mock.patch.object(JOIN.time, "monotonic", side_effect=lambda: clock["t"]), \
             mock.patch.object(JOIN.time, "sleep"), \
             mock.patch.object(JOIN, "write_join_observation", side_effect=observe):
            receipt = JOIN._join_snapshot(
                jobs=self.jobs, initial=initial, refresh=refresh,
                identity={"parent_attempt_id": parent}, interval=0.01, timeout=123,
                liveness_command=None, liveness_probe_timeout=1.0, env=None,
                recovery=None, observation_jobs=self.jobs, observation_context=context,
            )

        records = [json.loads(path.read_text(encoding="utf-8"))
                   for path in (self.root / "pending-delivery").glob("*/*.json")]
        notices = [record["receipt"] for record in records
                   if record.get("receipt", {}).get("kind") == "supervision"
                   and record["receipt"].get("reason") == "process-unverifiable"]
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["monitored_attempt_ids"], [attempt])
        at_threshold = [item for item in observation_states if item[0] == 91.0]
        self.assertTrue(at_threshold, observation_states)
        self.assertEqual(at_threshold[-1][1:], ("attention", 91.0))
        self.assertTrue(any(t == 90.9 and state == "waiting" for t, state, _ in observation_states),
                        observation_states)

    def test_short_unverifiable_child_does_not_notice_while_sibling_runs(self):
        attempt, sibling, parent = "att-short-child", "att-live-sibling", "att-parent"
        namespace = D.process_namespace_identity()
        owner_metadata = {
            "attempt_id": parent, "parent_sid": "sess-short-child-owner",
            "parent_completion_delivery": "claude-parent-runtime",
            "owner_route_id": "rt-short-child", "harness": "claude",
        }
        owner = row("open", parent, "-", "owner", process_metadata=owner_metadata)
        live_metadata = {
            "pid": str(os.getpid()), "pid_start": D.process_start_ticks(os.getpid()),
            "pgid": str(os.getpid()), "pid_scope": "namespace-local",
            "pid_ns": namespace, "pid_observer_ns": namespace,
        }
        child_metadata = dict(live_metadata, harness="claude", launch_outcome="governed-process-reaped")
        unverifiable = dict(child_metadata, pid="99999999", pgid="99999999",
                            pid_ns="pid:[999999999]")
        receipt_metadata = dict(unverifiable)
        proof = D.QuiescenceProof(
            True, "cancellation-quiescence-proven", attempt, "exact-teardown",
            int(receipt_metadata["pgid"]), "empty", "empty", True,
            D._cancellation_quiescence_binding_digest(receipt_metadata),
        )
        with patch_split(D, "attempt_governed_process_quiescence",
                               return_value=D.ProcessQuiescence("quiescent", "fixture")), \
             patch_split(D, "prove_attempt_quiescence", return_value=proof):
            receipt_cleanup = D._terminal_cleanup_values(receipt_metadata)
        sibling_metadata = dict(live_metadata)
        live_child = row("open", attempt, parent, "execute", process_metadata=child_metadata)
        child_waiting = row("done", attempt, parent, "execute", process_metadata=unverifiable)
        child_ready = row("done", attempt, parent, "execute",
                          process_metadata=dict(receipt_metadata, **receipt_cleanup))
        sibling_line = row("open", sibling, parent, "sibling", process_metadata=sibling_metadata)
        clock = {"t": 0.0, "phase": 0}
        states = [(0.0, live_child), (61.0, child_waiting), (65.0, child_waiting),
                  (66.0, child_ready), (67.0, child_ready)]
        self.jobs.write_text(owner + live_child + sibling_line, encoding="utf-8")
        initial = JOIN.current_children(self.jobs, parent)

        def refresh(_attempts):
            clock["t"], child_line = states[min(clock["phase"], len(states) - 1)]
            clock["phase"] += 1
            self.jobs.write_text(owner + child_line + sibling_line, encoding="utf-8")
            return JOIN.current_children(self.jobs, parent)

        context = __import__("runtime_observation").ObservationContext(max_entries=8)
        with patch_split(D, "attempt_governed_process_quiescence",
                               return_value=D.ProcessQuiescence("quiescent", "fixture")), \
             patch_split(D, "prove_attempt_quiescence", return_value=proof), \
             mock.patch.object(JOIN.time, "monotonic", side_effect=lambda: clock["t"]), \
             mock.patch.object(JOIN.time, "sleep"):
            receipt = JOIN._join_snapshot(
                jobs=self.jobs, initial=initial, refresh=refresh,
                identity={"parent_attempt_id": parent}, interval=0.01, timeout=67,
                liveness_command=None, liveness_probe_timeout=1.0, env=None,
                recovery=None, observation_jobs=self.jobs, observation_context=context,
            )

        records = [json.loads(path.read_text(encoding="utf-8"))
                   for path in (self.root / "pending-delivery").glob("*/*.json")]
        notices = [record for record in records
                   if record.get("receipt", {}).get("kind") == "supervision"
                   and record["receipt"].get("reason") == "process-unverifiable"]
        self.assertEqual(receipt["state"], "timeout")
        by_attempt = {child["attempt_id"]: child for child in receipt["children"]}
        self.assertEqual(by_attempt[sibling]["reason"], "process-alive")
        self.assertEqual(len(notices), 0)


class SettlingReceiptNoticeTest(unittest.TestCase):
    """A normally finished child awaiting its post-exit receipt is settling."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs.log"
        self.parent = "att-parent"
        self.attempt = "att-settling-child"
        namespace = D.process_namespace_identity()
        self.owner = row("open", self.parent, "-", "owner", process_metadata={
            "attempt_id": self.parent, "parent_sid": "sess-settling-owner",
            "parent_completion_delivery": "claude-parent-runtime",
            "owner_route_id": "rt-settling", "harness": "claude",
        })
        live = {
            "pid": str(os.getpid()), "pid_start": D.process_start_ticks(os.getpid()),
            "pgid": str(os.getpid()), "pid_scope": "namespace-local",
            "pid_ns": namespace, "pid_observer_ns": namespace, "harness": "claude",
            "launch_outcome": "governed-process-reaped", "attempt_id": self.attempt,
            "registered_worker": "1", "worker_type": "stage",
            "route_id": "rt-settling", "route_node": "execute",
        }
        exited = dict(live, pid="99999999", pgid="99999999", pid_ns="pid:[999999999]")
        proof = D.QuiescenceProof(
            True, "cancellation-quiescence-proven", self.attempt, "exact-teardown",
            int(exited["pgid"]), "empty", "empty", True,
            D._cancellation_quiescence_binding_digest(exited),
        )
        self.proof = proof
        with patch_split(D, "attempt_governed_process_quiescence",
                         return_value=D.ProcessQuiescence("quiescent", "fixture")), \
             patch_split(D, "prove_attempt_quiescence", return_value=proof):
            cleanup = D._terminal_cleanup_values(exited)
        self.live_line = row("open", self.attempt, self.parent, "execute", process_metadata=live)
        self.awaiting_line = row("done", self.attempt, self.parent, "execute", process_metadata=exited)
        self.ready_line = row("done", self.attempt, self.parent, "execute",
                              process_metadata=dict(exited, **cleanup))

    def join(self, phases, timeout):
        self.jobs.write_text(self.owner + phases[0][1], encoding="utf-8")
        initial = JOIN.current_children(self.jobs, self.parent)
        clock = {"t": 0.0, "phase": 0}
        observations = []

        def refresh(_attempts):
            clock["t"], line = phases[min(clock["phase"], len(phases) - 1)]
            clock["phase"] += 1
            self.jobs.write_text(self.owner + line, encoding="utf-8")
            return JOIN.current_children(self.jobs, self.parent)

        original_observe = JOIN.write_join_observation

        def observe(*args, **kwargs):
            result = original_observe(*args, **kwargs)
            value = JOIN.read_join_observation(self.jobs, {"parent_attempt_id": self.parent},
                                               now=time.time())
            observations.append((clock["t"], value.get("state")))
            return result

        context = __import__("runtime_observation").ObservationContext(max_entries=8)
        with patch_split(D, "attempt_governed_process_quiescence",
                         return_value=D.ProcessQuiescence("quiescent", "fixture")), \
             patch_split(D, "prove_attempt_quiescence", return_value=self.proof), \
             mock.patch.object(JOIN.time, "monotonic", side_effect=lambda: clock["t"]), \
             mock.patch.object(JOIN.time, "sleep"), \
             mock.patch.object(JOIN, "write_join_observation", side_effect=observe):
            receipt = JOIN._join_snapshot(
                jobs=self.jobs, initial=initial, refresh=refresh,
                identity={"parent_attempt_id": self.parent}, interval=0.01, timeout=timeout,
                liveness_command=None, liveness_probe_timeout=1.0, env=None,
                recovery=None, observation_jobs=self.jobs, observation_context=context,
            )
        notices = [record for record in (
                       json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.root / "pending-delivery").glob("*/*.json"))
                   if record.get("receipt", {}).get("kind") == "supervision"
                   and record["receipt"].get("reason") == "process-unverifiable"]
        return receipt, notices, observations

    def test_receipt_arriving_after_the_short_threshold_sends_no_notice(self):
        short, ceiling = JOIN.UNVERIFIABLE_NOTICE_SECONDS, JOIN.SETTLING_NOTICE_SECONDS
        late = 61.0 + (short + ceiling) / 2
        receipt, notices, observations = self.join([
            (0.0, self.live_line), (61.0, self.awaiting_line),
            (61.0 + short + 1, self.awaiting_line), (late, self.awaiting_line),
            (late + 1, self.ready_line), (late + 2, self.ready_line),
        ], timeout=late + 2)
        self.assertEqual(receipt["state"], "ready", receipt)
        self.assertEqual(notices, [])
        self.assertNotIn("attention", [state for _t, state in observations], observations)

    def test_receipt_that_never_arrives_is_noticed_once_at_the_settling_ceiling(self):
        ceiling = JOIN.SETTLING_NOTICE_SECONDS
        receipt, notices, observations = self.join([
            (0.0, self.live_line), (61.0, self.awaiting_line),
            (61.0 + ceiling - 0.1, self.awaiting_line), (61.0 + ceiling, self.awaiting_line),
            (62.0 + ceiling, self.awaiting_line),
        ], timeout=62.0 + ceiling)
        self.assertEqual(receipt["state"], "timeout")
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["receipt"]["monitored_attempt_ids"], [self.attempt])
        self.assertIn((61.0 + ceiling - 0.1, "waiting"), observations, observations)
        self.assertIn((61.0 + ceiling, "attention"), observations, observations)

    def test_a_wait_cut_into_short_joins_keeps_the_settling_clock(self):
        """RV-PR1602 finding 4: a supervisor that looks at its resources between join pieces
        starts a new join process every 30s. The child that ended normally and never gets its
        post-exit receipt is still noticed once at the settling ceiling, as one long join does."""
        self.jobs.write_text(self.owner + self.awaiting_line, encoding="utf-8")
        rows = JOIN.current_children(self.jobs, self.parent)
        clock = [0.0]

        def piece(seconds):
            # No observation context passed in: a fresh one, exactly as a new join process has.
            return JOIN._join_snapshot(
                jobs=self.jobs, initial=rows, refresh=lambda _: JOIN.current_children(self.jobs, self.parent),
                identity={"parent_attempt_id": self.parent}, interval=2.0, timeout=seconds,
                liveness_command=None, liveness_probe_timeout=1.0, env=None, observation_jobs=self.jobs)

        def notices():
            return [record for record in (
                        json.loads(path.read_text(encoding="utf-8"))
                        for path in (self.root / "pending-delivery").glob("*/*.json"))
                    if record.get("receipt", {}).get("reason") == "process-unverifiable"]

        with patch_split(D, "attempt_governed_process_quiescence",
                         return_value=D.ProcessQuiescence("quiescent", "fixture")), \
             patch_split(D, "prove_attempt_quiescence", return_value=self.proof), \
             mock.patch.object(JOIN.time, "monotonic", side_effect=lambda: clock[0]), \
             mock.patch.object(JOIN.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
             mock.patch("dispatch_supervision.materialize", wraps=__import__("dispatch_supervision").materialize) as told:
            early = [piece(30.0) for _ in range(19)]
            self.assertLess(clock[0], JOIN.SETTLING_NOTICE_SECONDS)
            self.assertEqual(notices(), [])
            later = [piece(30.0) for _ in range(5)]
        self.assertGreaterEqual(clock[0], JOIN.SETTLING_NOTICE_SECONDS)
        self.assertEqual({receipt["state"] for receipt in early + later}, {"timeout"})
        self.assertEqual(len(notices()), 1)
        self.assertEqual(notices()[0]["receipt"]["monitored_attempt_ids"], [self.attempt])
        # The recorded notice is carried too: later pieces do not record it again.
        self.assertEqual(told.call_count, 1)

    def _cut_wait(self, gap, pieces=24):
        """30s join pieces with `gap` seconds between them, each a fresh join process."""
        self.jobs.write_text(self.owner + self.awaiting_line, encoding="utf-8")
        rows = JOIN.current_children(self.jobs, self.parent)
        clock = [0.0]
        receipts = []
        with patch_split(D, "attempt_governed_process_quiescence",
                         return_value=D.ProcessQuiescence("quiescent", "fixture")), \
             patch_split(D, "prove_attempt_quiescence", return_value=self.proof), \
             mock.patch.object(JOIN.time, "monotonic", side_effect=lambda: clock[0]), \
             mock.patch.object(JOIN.time, "time", side_effect=lambda: 10000.0 + clock[0]), \
             mock.patch.object(JOIN.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
             mock.patch("dispatch_supervision.materialize",
                        wraps=__import__("dispatch_supervision").materialize) as told:
            for index in range(pieces):
                receipts.append(JOIN._join_snapshot(
                    jobs=self.jobs, initial=rows, refresh=lambda _: rows,
                    identity={"parent_attempt_id": self.parent}, interval=2.0, timeout=30.0,
                    liveness_command=None, liveness_probe_timeout=1.0, env=None,
                    observation_jobs=self.jobs))
                if index + 1 < pieces:
                    clock[0] += gap
        notices = [record for record in (
                       json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.root / "pending-delivery").glob("*/*.json"))
                   if record.get("receipt", {}).get("reason") == "process-unverifiable"]
        return receipts, notices, told.call_count, clock[0]

    def test_a_wait_cut_into_short_joins_far_apart_keeps_the_settling_clock(self):
        """RV-PR1602-R2 finding 2: a display record older than 120s is stale for display, but the
        same parent still waiting on the same unsettled child keeps that child's settling clock
        and its recorded notice: exactly one notice whether pieces are 121s or 300s apart."""
        for gap in (121.0, 300.0):
            with self.subTest(gap=gap):
                self.setUp()
                receipts, notices, told, elapsed = self._cut_wait(gap)
                self.assertGreater(elapsed, JOIN.SETTLING_NOTICE_SECONDS)
                self.assertEqual({receipt["state"] for receipt in receipts}, {"timeout"})
                self.assertEqual(len(notices), 1, (gap, notices))
                self.assertEqual(notices[0]["receipt"]["monitored_attempt_ids"], [self.attempt])
                self.assertEqual(told, 1)

    def test_a_far_older_record_carries_only_the_same_parents_same_unsettled_child(self):
        identity = {"parent_attempt_id": self.parent}
        JOIN.write_join_observation(
            self.jobs, identity,
            [{"attempt_id": self.attempt, "readiness": "pending", "reason": "process-unverifiable"},
             {"attempt_id": "att-alive-child", "readiness": "pending", "reason": "process-alive"}],
            elapsed=700, recovery_results={}, eligible_attempt_ids={self.attempt},
            unverifiable_seconds={self.attempt: 700.0}, notified_attempt_ids={self.attempt})
        path = JOIN.join_observation_path(self.jobs, identity)
        value = json.loads(path.read_text(encoding="utf-8"))
        value["observed_at"] -= 3600
        path.write_text(json.dumps(value), encoding="utf-8")
        # Stale for any display reader...
        self.assertEqual(JOIN.read_join_observation(self.jobs, identity), {})
        # ...but the same parent's same unsettled child keeps its clock (gap included) and notice.
        since, notified = JOIN.joined_observation_history(
            self.jobs, identity, {self.attempt, "att-alive-child", "att-new-child"})
        self.assertEqual(set(since), {self.attempt})
        self.assertGreaterEqual(time.monotonic() - since[self.attempt], 700 + 3600 - 1)
        self.assertEqual(notified, {self.attempt})
        # Another parent, or the next wait's new attempt, does not inherit it.
        self.assertEqual(JOIN.joined_observation_history(
            self.jobs, {"parent_attempt_id": "att-other-parent"}, {self.attempt}), ({}, set()))
        self.assertEqual(JOIN.joined_observation_history(
            self.jobs, identity, {"att-new-child"}), ({}, set()))


class RegisteredDeliveryExpiryHelperTest(unittest.TestCase):
    def _completed_delivery(self, root, attempt, pid, start, ns=None, extra=""):
        jobs = root / "jobs.log"
        row = ReconcilePendingDeliveryTest()._row(attempt, ancestry=(str(pid), str(start)))
        if ns is not None:
            row += f",parent_runtime_ns={ns}"
        row += extra
        jobs.write_text(row + "\n", encoding="utf-8")
        self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-marker"))
        self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, attempt))
        owner = JOIN.current_attempt_row(jobs, attempt)
        record = JOIN.pending_delivery.read(
            jobs.resolve(strict=False).parent, owner.metadata["parent_sid"],
            owner.metadata["delivery_id"])
        self.assertIsNotNone(record)
        return jobs, owner.metadata, record

    def test_helper_exposes_the_same_positive_dead_expiry_used_by_reconcile(self):
        helper = getattr(JOIN, "expire_pending_for_dead_recipient", None)
        self.assertTrue(callable(helper), "single-record expiry helper is missing")
        with tempfile.TemporaryDirectory() as tmp:
            jobs, metadata, record = self._completed_delivery(
                Path(tmp), "att-helper-dead", 999999999, "123456789")
            result = helper(jobs, metadata, record, attempt_id="att-helper-dead")
            self.assertEqual(result, "expired")
            reread = JOIN.pending_delivery.read(
                jobs.parent, metadata["parent_sid"], record["delivery_id"])
            self.assertEqual((reread["state"], reread["expiry_reason"]),
                             ("expired", "recipient-session-gone"))

    def test_helper_never_expires_live_unknown_wrong_digest_or_changed_lineage(self):
        helper = getattr(JOIN, "expire_pending_for_dead_recipient", None)
        self.assertTrue(callable(helper), "single-record expiry helper is missing")
        import dispatch_seat_handover as handover
        cases = (
            ("live", os.getpid(), D.process_start_ticks(os.getpid()), "pending"),
            ("unknown", 424242, "111222333", "pending"),
            ("wrong-digest", 999999999, "123456789", "skipped"),
            ("wrong-row-revision", 999999999, "123456789", "skipped"),
            ("changed-lineage", 999999999, "123456789", "protected"),
        )
        for label, pid, start, expected in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                jobs, metadata, record = self._completed_delivery(
                    Path(tmp), "att-helper-" + label, pid, start)
                candidate = dict(record)
                patches = []
                if label == "unknown":
                    patches.append(patch_split(
                        D, "_proc_observation", return_value=("inaccessible", "", "")))
                elif label == "wrong-digest":
                    candidate["recipient_digest"] = "0" * 64
                elif label == "wrong-row-revision":
                    candidate["row_revisions"][candidate["attempt_ids"][0]] = "foreign-revision"
                elif label == "changed-lineage":
                    patches.append(mock.patch.object(
                        handover, "effective_parent", return_value="live-successor"))
                with contextlib.ExitStack() as stack:
                    for patcher in patches:
                        stack.enter_context(patcher)
                    result = helper(jobs, metadata, candidate,
                                    attempt_id="att-helper-" + label)
                self.assertEqual(result, expected)
                reread = JOIN.pending_delivery.read(
                    jobs.parent, metadata["parent_sid"], record["delivery_id"])
                self.assertEqual(reread["state"], "pending")

    def test_replaced_recipient_expiry_requires_the_exact_live_runtime_and_original_parent(self):
        # #1410: the session was replaced inside a live runtime, so the dead-recipient rule does
        # not apply. Only the next session of that very runtime, with the original parent still
        # the effective recipient, may expire the exact record.
        helper = getattr(JOIN, "expire_pending_for_replaced_recipient", None)
        self.assertTrue(callable(helper), "replaced-recipient expiry helper is missing")
        import dispatch_seat_handover as handover
        pid, start = os.getpid(), D.process_start_ticks(os.getpid())
        ns = D.process_namespace_identity(pid)
        binding = (str(pid), str(start), ns)
        cases = (
            ("exact", pid, start, ns, binding, "expired"),
            ("other-pid", pid, start, ns, (str(pid + 1), str(start), ns), "pending"),
            ("other-start", pid, start, ns, (str(pid), str(start) + "0", ns), "pending"),
            ("other-namespace", pid, start, ns, (str(pid), str(start), ns + "0"), "pending"),
            ("binding-missing-part", pid, start, ns, (str(pid), str(start), ""), "pending"),
            ("row-without-namespace", pid, start, None, binding, "pending"),
            ("dead-runtime", 999999999, "123456789", ns, ("999999999", "123456789", ns), "pending"),
            ("wrong-digest", pid, start, ns, binding, "skipped"),
            ("wrong-row-revision", pid, start, ns, binding, "skipped"),
            ("changed-lineage", pid, start, ns, binding, "protected"),
        )
        for label, row_pid, row_start, row_ns, bound, expected in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                jobs, metadata, record = self._completed_delivery(
                    Path(tmp), "att-replaced-" + label, row_pid, row_start, row_ns)
                candidate = json.loads(json.dumps(record))
                patches = []
                if label == "wrong-digest":
                    candidate["recipient_digest"] = "0" * 64
                elif label == "wrong-row-revision":
                    candidate["row_revisions"][candidate["attempt_ids"][0]] = "foreign-revision"
                elif label == "changed-lineage":
                    patches.append(mock.patch.object(
                        handover, "effective_parent", return_value="successor-session"))
                with contextlib.ExitStack() as stack:
                    for patcher in patches:
                        stack.enter_context(patcher)
                    result = helper(jobs, metadata, candidate, attempt_id="att-replaced-" + label,
                                    runtime_binding=bound)
                self.assertEqual(result, expected)
                reread = JOIN.pending_delivery.read(
                    jobs.parent, metadata["parent_sid"], record["delivery_id"])
                if expected == "expired":
                    self.assertEqual((reread["state"], reread["expiry_reason"]),
                                     ("expired", "recipient-session-replaced"))
                else:
                    self.assertEqual(reread["state"], "pending")
        # The dead-recipient rule keeps its own reason and does not expire a live runtime.
        with tempfile.TemporaryDirectory() as tmp:
            jobs, metadata, record = self._completed_delivery(Path(tmp), "att-replaced-dead-rule", pid, start, ns)
            self.assertEqual(JOIN.expire_pending_for_dead_recipient(
                jobs, metadata, record, attempt_id="att-replaced-dead-rule"), "pending")

    def test_periodic_sweep_calls_the_shared_single_record_rule(self):
        helper = getattr(JOIN, "expire_pending_for_dead_recipient", None)
        self.assertTrue(callable(helper), "reconcile must share the single-record expiry rule")
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text(
                ReconcilePendingDeliveryTest()._row(
                    "att-helper-sweep", ancestry=("999999999", "123456789")) + "\n",
                encoding="utf-8",
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-helper-sweep", "completed-marker"))
            self.assertIsNotNone(JOIN.materialize_after_terminal_close(jobs, "att-helper-sweep"))
            with mock.patch.object(JOIN, "expire_pending_for_dead_recipient",
                                   wraps=helper) as shared_rule:
                result = JOIN.reconcile_pending_delivery(jobs)
            self.assertEqual(result["expired"], 1)
            self.assertEqual(shared_rule.call_count, 1)

    def test_adoption_committed_at_effect_boundary_keeps_dead_parent_delivery_pending(self):
        import dispatch_seat_handover as handover
        import session_tidy
        import pane_ownership
        import contextlib
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "jobs.log"
            attempt = "att-helper-seat-race"
            row = ReconcilePendingDeliveryTest()._row(
                attempt, ancestry=("999999999", "123456789"))
            fields = row.split("\t")
            fields[5] += ",worker_type=owner,route_hash=sha256:" + "a" * 64
            jobs.write_text("\t".join(fields) + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-marker"))
            JOIN.materialize_after_terminal_close(jobs, attempt)
            owner = JOIN.current_attempt_row(jobs, attempt).metadata
            record = JOIN.pending_delivery.read(jobs.parent, owner["parent_sid"], owner["delivery_id"])
            self.assertIsNotNone(record)

            pane = "fixture:dead-recipient-race"
            env = {"XDG_STATE_HOME": str(root / "state"),
                   "HARNESS_STATE_ROOT": str(root / "state" / "hearting"),
                   "HERDR_PANE_ID": pane, "AGENT_DISPATCH_JOBS": str(jobs)}
            proof = mock.patch.object(pane_ownership, "verified_pane",
                                      side_effect=lambda value, *a, **kw: value or "")
            proof.start()
            self.addCleanup(proof.stop)
            with mock.patch.dict(os.environ, env, clear=False):
                seat = session_tidy.resolve_seat("claude", str(root), os.environ)
                original_lock = session_tidy.seat_lock
                successor = "sess-dead-recipient-successor"
                adopted = threading.Event()
                writer_lock_attempt = threading.Event()
                order = []
                local = threading.local()
                effect_thread = threading.get_ident()

                def commit_adoption():
                    with original_lock(seat.key):
                        now = session_tidy.now_epoch()
                        session_tidy.record_event(seat, "claude", owner["parent_sid"], "start",
                                                  cwd=str(root), now=now - 2)
                        self.assertEqual(handover.publish_snapshot_locked(
                            seat, "claude", owner["parent_sid"],
                            [handover.binding_of(jobs, owner)], jobs=jobs, now=now - 1), 1)
                        session_tidy.record_event(seat, "claude", successor, "start",
                                                  source="clear", cwd=str(root), now=now)
                        self.assertIsNotNone(handover.record_locked(
                            seat, "claude", successor, "start", "clear", now))
                    order.append("adopted")
                    adopted.set()

                @contextlib.contextmanager
                def observed_lock(key, *, wait=None):
                    if (key.startswith("lineage-binding-")
                            and threading.get_ident() != effect_thread):
                        writer_lock_attempt.set()
                    with original_lock(key, wait=wait):
                        previous = getattr(local, "binding", False)
                        if key.startswith("lineage-binding-"):
                            local.binding = True
                        try:
                            yield
                        finally:
                            local.binding = previous

                real_effective_parent = handover.effective_parent
                reads = {"count": 0}

                def synchronized_real_read(meta, registry, **kwargs):
                    current = real_effective_parent(meta, registry, **kwargs)
                    if meta.get("attempt_id") == attempt and current == owner["parent_sid"]:
                        reads["count"] += 1
                        # The second real ownership read is inside the effect
                        # transaction. On the old implementation no stable
                        # binding mutex exists, so commit the real first clear
                        # in the validation/effect gap. On the fixed path, the
                        # writer waits for that mutex and commits after expiry.
                        if reads["count"] == 2:
                            if getattr(local, "binding", False):
                                def writer():
                                    commit_adoption()
                                thread = threading.Thread(target=writer, daemon=True)
                                thread.start()
                                self.assertTrue(writer_lock_attempt.wait(2),
                                                "writer did not reach the real binding lock")
                            else:
                                commit_adoption()
                    return current

                real_expire = JOIN.pending_delivery.expire_if_due

                def mark_expiry(*args, **kwargs):
                    order.append("expired")
                    return real_expire(*args, **kwargs)

                with mock.patch.object(session_tidy, "seat_lock", side_effect=observed_lock), \
                     mock.patch.object(handover, "effective_parent",
                                       side_effect=synchronized_real_read), \
                     mock.patch.object(JOIN.pending_delivery, "expire_if_due",
                                       side_effect=mark_expiry):
                    result = JOIN.expire_pending_for_dead_recipient(
                        jobs, owner, record, attempt_id=attempt)

                self.assertTrue(adopted.wait(3), "first adoption did not finish after effect release")
                self.assertEqual(handover.effective_parent(owner, jobs), successor)
                retained = JOIN.pending_delivery.read(jobs.parent, owner["parent_sid"],
                                                       owner["delivery_id"])
                self.assertEqual(retained["state"], "expired")
                self.assertEqual(result, "expired")
                self.assertLess(order.index("expired"), order.index("adopted"), order)

    def test_unreadable_snapshot_protects_only_what_its_own_seat_may_have_handed_on(self):
        import dispatch_seat_handover as handover

        for followed, settled, state in ((True, "protected", "pending"), (False, "expired", "expired")):
            with self.subTest(followed=followed), tempfile.TemporaryDirectory() as tmp:
                jobs, metadata, record = self._completed_delivery(
                    Path(tmp), "att-first-binding-unreadable", 999999999, "123456789",
                    extra=",worker_type=owner,route_hash=sha256:" + "a" * 64)
                self.assertTrue(handover.eligible_row(metadata))
                with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(tmp) / "state"),
                                                  "HARNESS_STATE_ROOT": str(Path(tmp) / "state" / "hearting")}):
                    snapshot_dir = handover._snapshot_dir()
                    snapshot_dir.mkdir(parents=True, exist_ok=True)
                    (snapshot_dir / "malformed.json").write_text("{", encoding="utf-8")
                    ledger = snapshot_dir.parent / "sessions" / "malformed.jsonl"
                    ledger.parent.mkdir()
                    ledger.write_text("".join(json.dumps(
                        {"ts": ts, "harness": "claude", "sid": sid, "event": "start"}) + "\n"
                        for ts, sid in ((1, metadata["parent_sid"] if followed else "someone"), (2, "next"))))
                    result = JOIN.expire_pending_for_dead_recipient(
                        jobs, metadata, record, attempt_id="att-first-binding-unreadable")
                    self.assertEqual(result, settled)
                    retained = JOIN.pending_delivery.read(
                        jobs.parent, metadata["parent_sid"], record["delivery_id"])
                    self.assertEqual(retained["state"], state)

    def test_binding_mutex_contention_skips_without_changing_delivery(self):
        import dispatch_seat_handover as handover

        with tempfile.TemporaryDirectory() as tmp:
            jobs, metadata, record = self._completed_delivery(
                Path(tmp), "att-first-binding-contention", 999999999, "123456789")
            ready, release = Path(tmp) / "lock-ready", Path(tmp) / "release-lock"
            binding = json.dumps(handover.binding_of(jobs, metadata))
            helper = (
                "import json,sys,time; from pathlib import Path; "
                f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r}); "
                "import dispatch_seat_handover as h; "
                f"binding=json.loads({binding!r}); ready=Path({str(ready)!r}); "
                f"release=Path({str(release)!r}); "
                "ctx=h.binding_mutexes([binding], wait=None); ctx.__enter__(); "
                "ready.touch(); "
                "deadline=time.monotonic()+30; "
                "exec('while not release.exists() and time.monotonic()<deadline: time.sleep(0.01)'); "
                "ctx.__exit__(None,None,None)"
            )
            holder = subprocess.Popen([sys.executable, "-c", helper], cwd=str(Path(__file__).resolve().parents[1]),
                                      env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            # Bound covers the holder subprocess's startup and imports under
            # load; the condition waited on is the mutex being held (ready).
            deadline = time.monotonic() + 30
            while not ready.exists() and time.monotonic() < deadline and holder.poll() is None:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "fixture subprocess did not acquire the real binding mutex")
            try:
                result = JOIN.expire_pending_for_dead_recipient(
                    jobs, metadata, record, attempt_id="att-first-binding-contention")
            finally:
                release.touch()
                try:
                    _output, holder_error = holder.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    holder.communicate(timeout=30)
                    self.fail("binding mutex holder subprocess exceeded its deadline")
            self.assertEqual(holder.returncode, 0, holder_error)
            self.assertEqual(result, "protected")
            retained = JOIN.pending_delivery.read(
                jobs.parent, metadata["parent_sid"], record["delivery_id"])
            self.assertEqual(retained["state"], "pending")


# These subclasses reuse the parent's fixture for their own tests and override none of its
# setUp, tearDown, class attributes or helpers: the inherited tests would only run again.
for _klass, _parent in (
    (DeferredCompletionClosureTest, FinishedChildClosure),
    (RefusedCompletionHandOverTest, FinishedChildClosure),
):
    for _name in dir(_parent):
        if _name.startswith("test") and callable(getattr(_parent, _name)) and _name not in _klass.__dict__:
            setattr(_klass, _name, None)
del _klass, _parent, _name  # a module-level class alias would be collected again


if __name__ == "__main__":
    unittest.main()
