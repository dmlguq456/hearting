#!/usr/bin/env python3
"""SD-111 P4: dispatch_session_sweep unit tests.

Every fixture injects HOME/XDG_STATE_HOME/HARNESS_STATE_ROOT into an isolated
temp tree and appends the actual values to evidence/sd111/fixture_env.tsv
(plan §10.1 hard gate), matching P1/P2's own fixture pattern.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import base64
import contextlib
import hashlib
import io
import itertools
import json
import os
import shutil
import subprocess
import select
import socket
import threading
from pathlib import Path
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock
from types import SimpleNamespace
from split_module_fixture import patch_split, split_patch  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


PD = _load("dispatch_pending_delivery", HERE / "dispatch_pending_delivery.py")
PM = _load("peer_message_rearm", HERE / "peer-message.py")
SWEEP = _load("dispatch_session_sweep", HERE / "dispatch_session_sweep.py")
HOOK = _load("dispatch_session_sweep_hook", ROOT / "hooks/dispatch-session-sweep.py")
REQUEST_RECONNECT = SWEEP.request_obligation_reconciliation
import dispatch_batch_obligations as OBLIGATIONS  # noqa: E402
import peer_obligations  # noqa: E402
sys.path.insert(0, str(ROOT / "tools"))
import fixture_processes  # noqa: E402

FIXTURE_ENV_LOG = os.environ.get("SD111_FIXTURE_ENV_LOG")


# Emitted bytes frozen from 2854679, independent of recovery constants.
_FROZEN_NOTICE_DELIVERY_HEADER = (
    "Hearting notice about work you started (a paused route resumed, a remote run ended). "
    "Report observed metrics, trend, and elapsed or ETA against the criteria and plan; state when unavailable. "
    "Act only where a line's required_action asks for it. "
    "Do not start Monitor, dispatch-wait, or a polling loop."
)
_FROZEN_GATE_DELIVERY_HEADER = (
    "Hearting human gate awaiting your decision (SD-123/129). Read the named artifact "
    "(an interview file or a frame summary), put the [방향 확인] card and every interview "
    "question to the user through AskUserQuestion -- one topic at a time, in plain words, "
    "recommended answer first -- then record the answer with `workflow-supervisor.py "
    "release --route <route file> --gate <name> --decision proceed|revise|stop "
    "[--answers <file from frame_interview.py answers-template>]`. The owner is waiting on "
    "`await-release` or has paused at the gate; the release continues the work either way. "
    "Do not start Monitor, dispatch-wait, or a polling loop."
)
_FROZEN_COMPLETION_DELIVERY_HEADER = (
    "Hearting runtime delivery. Follow required_action; inspect-recovery is diagnostic. "
    "Follow route's next-action receipt; runtime-v1 owners close/finalize. "
    "Tracked-Workflow Continuation. Keep new failures/conflicts, unfinished work, questions; "
    "no Monitor/dispatch-wait/polling."
)
_FROZEN_LEGACY_COMPLETION_DELIVERY_HEADER = (
    "Hearting runtime delivery (SD-111 durable pending records for this session). "
    "Follow each receipt's required_action. advance-completed confirms that attempt's "
    "completion: read its exact result and perform already approved parent review/follow-through "
    "this turn or its existing registered continuation. Receipt, queue consumption and ACK are not execution. "
    "On the first user-facing close of material work, explain what changed and why, observed before/after, "
    "checks actually run (including reused, skipped, and unrun checks), applicable commit/PR/deployment/serving, "
    "and limits or remaining work; do not invent deployment or operating results. Follow the owning "
    "route's next-action receipt for any remaining stages. Runtime-v1 owners have "
    "runtime-owned close/finalize; a closed route needs no restart. "
    "inspect-recovery is a runtime diagnostic, not a request for a user decision. "
    "For other unresolved actions use the exact checked recovery surface. "
    "An automatic repeat of the same exact result or cleanup-only notice after follow-through was handled "
    "does not repeat the action or request a new user ACK; preserve new failures, conflicts, unfinished work, "
    "and direct user questions. "
    "Do not start Monitor, dispatch-wait, or a polling loop."
)
_FROZEN_PREVIOUS_RUNTIME_V1_FOLLOWUP = (
    "Original request/format apply. Review result; do approved follow-through or existing "
    "continuation. First close: changes/why, before/after, checks run/reused/skipped/unrun, "
    "commit/PR/deployment/serving, limits. No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
_FROZEN_PREVIOUS_RUNTIME_V1_SUMMARY_FOLLOWUP = (
    "Original request/format apply. Review result; do approved follow-through or existing "
    "continuation. First close: show the runtime summary below to the person first, as written; "
    "then add what it does not show of changes/why, before/after, checks run/reused/skipped/unrun, "
    "commit/PR/deployment/serving, limits. No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
_FROZEN_SHORT_RUNTIME_V1_FOLLOWUP = (
    "Original request/format apply. Review the result and continue approved work or its existing "
    "continuation. First close: give the result in one or two sentences, preserve any important "
    "remaining failure, unfinished work, or user-impacting limit, ask for at most one necessary "
    "decision, and point to the detailed record.  No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
_FROZEN_SHORT_RUNTIME_V1_SUMMARY_FOLLOWUP = (
    "Original request/format apply. Review the result and continue approved work or its existing "
    "continuation. First close: give the result in one or two sentences; preserve any important "
    "remaining failure, unfinished work, or user-impacting limit; ask for at most one decision the "
    "person must make; and point to the detailed record. Keep the runtime summary below as agent "
    "context and record; do not reproduce it for the person.  No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
_FROZEN_DECISION_RUNTIME_V1_FOLLOWUP = (
    "Original request/format apply. Review the result and continue approved work or its existing "
    "continuation. First close: give the result in one or two sentences, preserve any important "
    "remaining failure, unfinished work, or user-impacting limit, ask only what only the person can "
    "decide, state a recommended in-scope next step (such as fixing and re-testing) as proceeding, "
    "and point to the detailed record.  No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
_FROZEN_DECISION_RUNTIME_V1_SUMMARY_FOLLOWUP = (
    "Original request/format apply. Review the result and continue approved work or its existing "
    "continuation. First close: give the result in one or two sentences; preserve any important "
    "remaining failure, unfinished work, or user-impacting limit; ask only what only the person can "
    "decide and state a recommended in-scope next step (such as fixing and re-testing) as proceeding; "
    "and point to the detailed record. Keep the runtime summary below as agent context and record; "
    "do not reproduce it for the person.  No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
# The completion header and runtime-v1 follow-ups v4.32.4 shipped (frozen bytes).
_FROZEN_SHIPPED_COMPLETION_DELIVERY_HEADER = (
    "Hearting runtime delivery. Follow required_action/next-action receipt; "
    "inspect-recovery: diagnostic. runtime-v1 finalizes. Tracked-Workflow Continuation. "
    "Keep new failures/conflicts, unfinished work, questions; no extra "
    "harness-scheduled calls/Monitor/dispatch-wait/polling."
)
_FROZEN_SHIPPED_RUNTIME_V1_FOLLOWUP = (
    "Original request/format apply. Review the result and continue approved work or its existing "
    "continuation. First close: give the result in one or two sentences, preserve any important "
    "remaining failure, unfinished work, or user-impacting limit, ask only what only the person can "
    "decide, state a recommended in-scope, reversible next step (such as fixing and re-testing) as "
    "proceeding, and point to the detailed record.  No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
_FROZEN_SHIPPED_RUNTIME_V1_SUMMARY_FOLLOWUP = (
    "Original request/format apply. Review the result and continue approved work or its existing "
    "continuation. First close: give the result in one or two sentences; preserve any important "
    "remaining failure, unfinished work, or user-impacting limit; ask only what only the person can "
    "decide and state a recommended in-scope, reversible next step (such as fixing and re-testing) as "
    "proceeding; and point to the detailed record. Keep the runtime summary below as agent context and "
    "record; do not reproduce it for the person.  No harvest/restart/manual finalize. "
    "Receipt/ACK isn't execution; handled exact repeats need no ACK."
)
_FROZEN_LEGACY_RUNTIME_V1_FOLLOWUP = (
    "The requested work is complete, including its declared stages and runtime workflow/route/cycle settlement. "
    "Continue and complete the original user task itself, preserving every explicit content and output-format "
    "requirement from that request; this receipt supplements the task and does not replace it with a receipt-only response. "
    "Read the exact result and perform the already approved parent review/follow-through in this turn, "
    "or run its existing registered continuation. On the first user-facing close, explain what changed and why, "
    "the observed before/after, checks actually run (including reused, skipped, and unrun checks), applicable "
    "commit/PR/deployment/serving state, and limits or remaining work. Do not invent deployment or operating "
    "results. Receipt, queue consumption and ACK are not execution. No harvest, route restart, or manual "
    "finalization is required. An automatic repeat of this exact result or a cleanup-only notice after the "
    "follow-through is handled does not call for the same action or a new user ACK; preserve a new failure, "
    "conflict, unfinished work, or direct user question."
)


def _current_runtime_v1_followup():
    import dispatch_completion_join
    return dispatch_completion_join.RUNTIME_V1_FOLLOWUP_PREFIXES[False]


def _previous_native_body(text, *, legacy=False):
    _CURRENT_RUNTIME_V1_FOLLOWUP = _current_runtime_v1_followup()
    text = text.replace(SWEEP.GATE_DELIVERY_HEADER, _FROZEN_GATE_DELIVERY_HEADER, 1)
    text = text.replace(SWEEP.NOTICE_DELIVERY_HEADER, _FROZEN_NOTICE_DELIVERY_HEADER, 1)
    text = text.replace(SWEEP.COMPLETION_DELIVERY_HEADER,
                        _FROZEN_LEGACY_COMPLETION_DELIVERY_HEADER if legacy
                        else _FROZEN_COMPLETION_DELIVERY_HEADER, 1)
    text = text.replace(_CURRENT_RUNTIME_V1_FOLLOWUP,
                        _FROZEN_LEGACY_RUNTIME_V1_FOLLOWUP if legacy
                        else _FROZEN_PREVIOUS_RUNTIME_V1_FOLLOWUP, 1)
    return text


def _log_fixture_env(test_file: str, home: str, xdg: str, harness: str) -> None:
    if not FIXTURE_ENV_LOG:
        return
    with open(FIXTURE_ENV_LOG, "a", encoding="utf-8") as handle:
        handle.write(f"{test_file}\t{home}\t{xdg}\t{harness}\n")


def _claude_reply(sid):
    """The model's reply Claude Code writes after what a hook or a wake put into the conversation."""
    return {"type": "assistant", "sessionId": sid, "message": {
        "id": "msg-1", "model": "claude-fixture", "content": [{"type": "text", "text": "Read."}]}}


class _SlowRecoveryBarrier:
    """Hold the detached probe after entry until the test releases it."""

    def __init__(self, path: Path, timeout: float = 4.0):
        self.path = path
        self.timeout = timeout
        self._condition = threading.Condition()
        self._release_requested = False
        self._entered = False
        self._released = False
        self._finished = False
        self._error = None
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen(1)
        self._server.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, name="slow-recovery-barrier", daemon=True)
        self._thread.start()

    def _serve(self):
        try:
            while True:
                with self._condition:
                    if self._release_requested:
                        return
                try:
                    connection, _ = self._server.accept()
                except socket.timeout:
                    continue
                except OSError as exc:
                    with self._condition:
                        if not self._release_requested:
                            self._error = f"{type(exc).__name__}: {exc}"
                        self._condition.notify_all()
                    return
                with connection:
                    connection.settimeout(self.timeout)
                    try:
                        if connection.recv(1) != b"E":
                            raise RuntimeError("probe did not signal barrier entry")
                        with self._condition:
                            self._entered = True
                            self._condition.notify_all()
                            released = self._condition.wait_for(
                                lambda: self._release_requested
                            )
                        connection.sendall(b"R" if released else b"T")
                        with self._condition:
                            self._released = released
                            self._condition.notify_all()
                    except Exception as exc:
                        with self._condition:
                            self._error = f"{type(exc).__name__}: {exc}"
                            self._condition.notify_all()
                return
        finally:
            self._server.close()
            self.path.unlink(missing_ok=True)
            with self._condition:
                self._finished = True
                self._condition.notify_all()

    @property
    def error(self):
        with self._condition:
            return self._error

    @property
    def is_held(self):
        with self._condition:
            return self._entered and not self._release_requested and not self._finished

    def wait_until_entered(self, timeout: float) -> bool:
        with self._condition:
            ready = self._condition.wait_for(
                lambda: self._entered or self._error is not None or self._finished,
                timeout=timeout,
            )
            return ready and self._entered

    def release(self):
        with self._condition:
            self._release_requested = True
            self._condition.notify_all()

    def join(self, timeout: float = 5.0) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()


def _wait_for_child_exit(test_case, pid: int, timeout: float = 5.0):
    """Observe the detached fixture helper exit before its temporary tree is removed."""
    from dispatch_contract import pidfd_open

    try:
        pidfd = pidfd_open(pid, 0)
    except ProcessLookupError:
        return
    except OSError:
        pidfd = None
    if pidfd is not None:
        try:
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            if poller.poll(int(timeout * 1000)):
                return
            test_case.fail(f"detached recovery helper pid {pid} did not exit within {timeout}s")
        finally:
            os.close(pidfd)
        return

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        stat_path = Path(f"/proc/{pid}/stat")
        try:
            if stat_path.read_text(encoding="utf-8").split()[2] == "Z":
                return
        except OSError:
            return
        time.sleep(0.02)
    test_case.fail(f"detached recovery helper pid {pid} did not exit within {timeout}s")


def _finish_slow_recovery_probe(test_case, barrier, requests: Path, bodies: Path):
    """Release and observe the fixture server and any detached helper before teardown."""
    barrier.release()
    if not barrier.join():
        test_case.fail("slow recovery barrier server did not stop after release")
    if requests.exists():
        request_rows = _read_jsonl_after(test_case, requests)
        _read_jsonl_after(test_case, bodies)
        helper_pid = request_rows[0].get("child_pid")
        if helper_pid is not None:
            _wait_for_child_exit(test_case, helper_pid)


def _slow_recovery_probe(base: Path, record_path: Path, snapshot_path: Path,
                         barrier: _SlowRecoveryBarrier | None = None):
    """Instrument the common detached entry and hold only the existing ensure body."""
    support = base / "slow-recovery-site"
    support.mkdir(parents=True, exist_ok=True)
    requests = base / "common-recovery-requests.jsonl"
    bodies = base / "slow-recovery-bodies.jsonl"
    (support / "sitecustomize.py").write_text(
        "import json, os, socket, subprocess, time\n"
        "from pathlib import Path\n"
        "import peer_obligations\n"
        "_real_popen = subprocess.Popen\n"
        "_real_run = subprocess.run\n"
        "def _append(path, value):\n"
        "    with open(path, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(json.dumps(value) + '\\n')\n"
        "def _tracked_popen(args, *pos, **kwargs):\n"
        "    argv = [str(item) for item in args] if not isinstance(args, str) else [args]\n"
        "    child = _real_popen(args, *pos, **kwargs)\n"
        "    if len(argv) >= 3 and Path(argv[1]).name == 'peer-steward.py' and argv[2] == '__ensure-obligations':\n"
        "        _append(os.environ['R1_REQUEST_LOG'], {'pid': os.getpid(), 'child_pid': child.pid, 'argv': argv, 'cwd': kwargs.get('cwd'), 'start_new_session': kwargs.get('start_new_session')})\n"
        "    return child\n"
        "subprocess.Popen = _tracked_popen\n"
        "def _tracked_run(args, *pos, **kwargs):\n"
        "    argv = [str(item) for item in args] if not isinstance(args, str) else [args]\n"
        "    return _real_run(args, *pos, **kwargs)\n"
        "subprocess.run = _tracked_run\n"
        "def _slow_ensure(*args, **kwargs):\n"
        "    barrier_error = None\n"
        "    barrier_path = os.environ.get('R1_RECOVERY_BARRIER')\n"
        "    if barrier_path:\n"
        "        try:\n"
        "            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as barrier:\n"
        "                barrier.settimeout(float(os.environ['R1_RECOVERY_BARRIER_TIMEOUT']))\n"
        "                barrier.connect(barrier_path)\n"
        "                barrier.sendall(b'E')\n"
        "                barrier.settimeout(None)  # held until the test's finally releases it\n"
        "                if barrier.recv(1) != b'R':\n"
        "                    raise RuntimeError('recovery barrier was not released normally')\n"
        "        except Exception as exc:\n"
        "            barrier_error = f'{type(exc).__name__}: {exc}'\n"
        "    else:\n"
        "        time.sleep(float(os.environ['R1_RECOVERY_DELAY']))\n"
        "    try:\n"
        "        state = json.loads(Path(os.environ['R1_RECORD_PATH']).read_text(encoding='utf-8')).get('state')\n"
        "    except Exception as exc:\n"
        "        state = 'unreadable:' + type(exc).__name__\n"
        "    try:\n"
        "        snapshot = Path(os.environ['R1_SNAPSHOT_PATH']).read_text(encoding='utf-8')\n"
        "    except OSError:\n"
        "        snapshot = None\n"
        "    _append(os.environ['R1_BODY_LOG'], {'pid': os.getpid(), 'state': state, 'snapshot': snapshot, 'barrier_error': barrier_error, 'kwargs': {key: str(value) for key, value in kwargs.items()}})\n"
        "    return True\n"
        "peer_obligations.ensure_normal_runner = _slow_ensure\n",
        encoding="utf-8",
    )
    env = {
        "PYTHONPATH": str(support) + os.pathsep + str(Path(__file__).resolve().parent),
        "R1_REQUEST_LOG": str(requests),
        "R1_BODY_LOG": str(bodies),
        "R1_RECORD_PATH": str(record_path),
        "R1_SNAPSHOT_PATH": str(snapshot_path),
        "R1_RECOVERY_DELAY": "0.8",
    }
    if barrier is not None:
        env.update(R1_RECOVERY_BARRIER=str(barrier.path),
                   R1_RECOVERY_BARRIER_TIMEOUT=str(barrier.timeout))
    return env, requests, bodies


def _read_jsonl_after(test_case, path: Path, count: int = 1):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if path.exists():
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            if len(rows) >= count:
                return rows
        time.sleep(0.02)
    test_case.fail(f"timed out waiting for {count} rows in {path}")


class IsolatedRootMixin:
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="sd111-p4-")
        base = Path(self._tmp.name)
        home = base / "home"
        xdg = base / "xdg-state"
        harness = base / "harness-state"
        for d in (home, xdg, harness):
            d.mkdir(parents=True, exist_ok=True)
        self._env_patch = {
            "HOME": str(home),
            "XDG_STATE_HOME": str(xdg),
            "HARNESS_STATE_ROOT": str(harness),
            "AGENT_DISPATCH_JOBS": str(harness / "dispatch" / "jobs.log"),
            "AGENT_PEER_LEDGER_ROOT": str(harness / "peer-ledger"),
            "AGENT_HOME": str(ROOT),
            # A registered worker's inherited role flags alter nested lifecycle
            # behavior. The suite starts as a main session; adapter tests opt
            # into worker mode explicitly in their subprocess environments.
            "AGENT_SESSION_ROLE": "",
            "AGENT_DISPATCH_CHILD": "",
            "AGENT_DISPATCH_DEPTH": "",
        }
        if self._testMethodName == "test_real_clear_handover_delivers_late_and_aggregate_records_from_the_original_store":
            self._env_patch.update({"CODEX_THREAD_ID": "", "CODEX_SESSION_ID": "",
                                    "AGENT_DISPATCH_CURRENT_HARNESS": "",
                                    "AGENT_DISPATCH_CALLER_HARNESS": ""})
        self._saved_env = {k: os.environ.get(k) for k in self._env_patch}
        os.environ.update(self._env_patch)
        _log_fixture_env(
            "dispatch_session_sweep.test.py", str(home), str(xdg), str(harness)
        )
        self.root = harness / "dispatch"
        self.enterContext(mock.patch.object(peer_obligations, "ensure_normal_runner"))

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        # A real `__ensure-obligations` child starts the shared obligation runner
        # outside the in-process patch; it keeps writing obligations/ until reaped.
        fixture_processes.reap(self._tmp.name)
        self._tmp.cleanup()
        super().tearDown()


def _provider_failure_row(attempt):
    return (f"now\tdone\t/r\t/w\ttask\tattempt_id={attempt},attempt_schema_version=2,"
            "harness=codex,note=dead-runtime-error,failure_class=runtime")


# The refusal tail d94e5730d introduced, and the tail main delivered before it (47729d417).
_REFUSED_TAIL_NEW = ("The handle runs this review once more on this route without the refused harness "
                     "and model, or its receipt says why not and what to run (for a route pinned to "
                     "that harness, how to move the pin). No manual workflow/cycle finalization is implied.")
_REFUSED_TAIL_OLD = "No replacement launch or manual workflow/cycle finalization is implied."


def _refused_unit_leg_row(root, attempt, **extra):
    """A unit leg row whose end renders the refused-review follow-up (provider line + refusal tail)."""
    from route_identity import route_hash, route_id_from_hash
    route = {"work_request": {"text": "review", "owner_harness": "codex"}}
    route["route_hash"] = route_hash(route)
    route["route_id"] = route_id_from_hash(route["route_hash"])
    route_path = Path(root) / "unit-route.json"
    route_path.write_text(json.dumps(route))
    fields = {"dispatch_depth": "1", "worker_type": "worker", "workflow_completion": "runtime-v1",
              "route_file": str(route_path), "route_id": route["route_id"],
              "route_hash": route["route_hash"], "provider_failure_kind": "cyberPolicy", **extra}
    return _provider_failure_row(attempt) + "," + ",".join(
        f"{key}={value}" for key, value in fields.items())


def _receipt(**overrides):
    base = {
        "schema_version": 2,
        "state": "delivered",
        "parent_attempt_id": "att-0000000000000000000000000000aaaa",
        "job_registry": "/tmp/sd111p4/jobs.log",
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


def _project_settled_close(root, record, *, jobs=None):
    """Stand-in for a settled parent close: the carrier's in-memory view only."""
    receipt = record.get("receipt") or {}
    children = [dict(child, status="done", readiness="ready", reason="cancelled-by-parent",
                     required_action="advance-completed", delivery_classification="success")
                for child in receipt.get("children", [])]
    record["receipt"] = dict(receipt, children=children, delivery_classification="success")


class SweepTest(IsolatedRootMixin, unittest.TestCase):
    def test_recorded_publication_pending_delivery_is_light_for_all_carriers(self):
        import dispatch_terminal_commit as terminal
        import dispatch_supervision as supervision
        import artifact_producer
        fixture = _load("sweep_recorded_notice_fixture", HERE / "dispatch_notice_state.test.py")
        for carrier in ("claude-parent-runtime", "codex-native-queue", "opencode-turn"):
            with self.subTest(carrier=carrier):
                jobs, meta, request = fixture.recorded_owner_fixture(self.root / carrier, carrier=carrier)
                terminal._record_attempt(request, "producer-finalize-failed", "output-invalid: locator-invalid-component:artifacts/bad|name")
                notice = supervision.materialize(jobs, {"att-owner"}, reason="workflow-completion-pending")[0]
                with contextlib.ExitStack() as stack:
                    heavy = []
                    for module, names in ((terminal, ("owner_completion_state", "owner_completion_pending", "inspect_owner_completion",
                        "_completion_request", "_observe_settled_transaction", "_publication_observation")),
                        (artifact_producer, ("completed_spec_publication", "_code_spec_tree_changed", "_spec_bytes")),
                        (terminal._route_module(), ("terminal_gate_observation",))):
                        for name in names:
                            heavy.append(stack.enter_context(patch_split(module, name, side_effect=AssertionError(name))))
                    reader = stack.enter_context(mock.patch.object(terminal, "recorded_owner_completion_notice", wraps=terminal.recorded_owner_completion_notice))
                    begin = time.monotonic()
                    started = SWEEP.activate(jobs.parent, carrier, "parent", request_recovery=False)
                    startup_text = SWEEP.delivery_context([(jobs.parent, started)])
                    self.assertIn("output-invalid", startup_text)
                    self.assertEqual(PD.read(jobs.parent, "parent", notice["delivery_id"])["state"], "pending")
                    reader.reset_mock()
                    records, _ = SWEEP.sweep_deliver(jobs.parent, carrier, "parent")
                    self.assertEqual(len(records), 1)
                    text = SWEEP.delivery_context([(jobs.parent, records)])
                    self.assertIn("artifacts/bad|name", text)
                    self.assertIn("HEARTING_RECEIPT_V1", text)
                    self.assertEqual(reader.call_count, 1)
                    self.assertEqual(SWEEP.ack_delivered(jobs.parent, "parent", records, acked_by="fixture-parent"), 1)
                    self.assertEqual(PD.read(jobs.parent, "parent", notice["delivery_id"])["state"], "acked")
                    for check in heavy:
                        check.assert_not_called()
                    print(f"recorded pending {carrier}: {time.monotonic() - begin:.4f}s; heavy=0; select/render=1")

    def test_activation_filters_stale_without_claiming_or_rejecting_and_retains_duties(self):
        self._seed()
        did = "delivery-" + "a" * 32
        before = PD.read(self.root, "sess-owner", did)
        with mock.patch("dispatch_notice_state.notice_is_current", return_value=False), \
             mock.patch("peer_obligations.retain_registered_completion") as retain, \
             mock.patch.object(SWEEP, "_reconcile_canonical_dispatch_state") as recover:
            self.assertEqual(SWEEP.activate(self.root, "claude-parent-runtime", "sess-owner"), [])
            retain.assert_called_once()
            recover.assert_called_once_with(self.root)
        self.assertEqual(PD.read(self.root, "sess-owner", did), before)

    def test_claude_hook_renders_recorded_pending_then_flushes_before_ack(self):
        import dispatch_terminal_commit as terminal
        import dispatch_supervision as supervision
        fixture = _load("claude_recorded_notice_fixture", HERE / "dispatch_notice_state.test.py")
        jobs, meta, request = fixture.recorded_owner_fixture(self.root)
        terminal._record_attempt(request, "output-invalid", "locator-invalid-component:artifacts/first|bad")
        notice = supervision.materialize(jobs, {"att-owner"}, reason="workflow-completion-pending")[0]
        class Output(io.StringIO):
            flushed = False
            def flush(self):
                self.flushed = True
        for event, expected_state in (("SessionStart", "pending"), ("UserPromptSubmit", "acked")):
            output = Output()
            observed = []
            def recovery(*, lifecycle_root=None):
                observed.append((output.flushed, PD.read(self.root, "parent", notice["delivery_id"])["state"]))
            begin = time.monotonic()
            with mock.patch.object(HOOK, "resolve_agent_home", return_value=ROOT), \
                 patch_split(HOOK, "dispatch_state_roots", return_value=(self.root, self.root)), \
                 mock.patch.object(HOOK, "request_obligation_reconciliation", side_effect=recovery), \
                 mock.patch.object(terminal, "owner_completion_pending", side_effect=AssertionError("heavy selection")) as full, \
                 mock.patch.object(terminal, "inspect_owner_completion", side_effect=AssertionError("heavy render")) as inspect, \
                 mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": "parent", "hook_event_name": event}))), \
                 mock.patch.object(sys, "stdout", output):
                self.assertEqual(HOOK.main(), 0)
            body = json.loads(output.getvalue())["hookSpecificOutput"]
            self.assertEqual(body["hookEventName"], event)
            self.assertIn("first|bad", body["additionalContext"])
            self.assertEqual(observed, [(True, expected_state)])
            full.assert_not_called()
            inspect.assert_not_called()
            print(f"Claude {event} recorded pending hook: {time.monotonic() - begin:.4f}s; state={expected_state}; heavy=0")

    def test_worker_hook_flushes_and_acks_before_requesting_global_recovery(self):
        self._seed()
        hook = _load("worker_sweep_latency_fixture", ROOT / "hooks/dispatch-session-sweep.py")
        class Output(io.StringIO):
            flushed = False
            def flush(self):
                self.flushed = True
        output = Output()
        delivery_id = "delivery-" + "a" * 32
        observed = []
        def recovery(*, lifecycle_root=None):
            observed.append((output.flushed, delivery_id in output.getvalue(),
                             PD.read(self.root, "sess-owner", delivery_id)["state"]))
        with mock.patch.object(hook, "resolve_agent_home", return_value=ROOT), \
             patch_split(hook, "dispatch_state_roots", return_value=(self.root,)), \
             mock.patch("peer_obligations.request_obligation_recovery", side_effect=recovery) as request, \
             mock.patch("dispatch_batch_obligations.ensure_observers") as expensive, \
             mock.patch.dict(os.environ, {"AGENT_SESSION_ROLE": "worker", "AGENT_DISPATCH_DEPTH": "2"}), \
             mock.patch.object(sys, "stdin", io.StringIO('{"session_id":"sess-owner","hook_event_name":"UserPromptSubmit"}')), \
             mock.patch.object(sys, "stdout", output):
            self.assertEqual(hook.main(), 0)
        expensive.assert_not_called()
        request.assert_called_once_with(lifecycle_root=ROOT)
        self.assertEqual(observed, [(True, True, "acked")])
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["attempts"], 1)
        again, _ = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual(again, [])

    def test_records_past_the_prompt_budget_stay_pending_for_the_next_prompt(self):
        # Claude cancels a prompt hook at 10 s. Even when the budget is already
        # spent before the first claim, the first record is still attempted so
        # a pass under repeated load always makes minimal progress; records
        # past the budget stay pending for the next pass.
        self._seed()
        later = "delivery-" + "b" * 32
        child = "att-0000000000000000000000000000cccc"
        receipt = _receipt()
        receipt["children"] = [dict(receipt["children"][0], attempt_id=child)]
        self._seed(delivery_id=later, attempt_ids=[child], row_revisions={child: "deadbeef"},
                   receipt=receipt)
        with mock.patch.object(SWEEP, "DELIVER_BUDGET_SECONDS", 0):
            first, _ = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
            self.assertEqual(len(first), 1)
            left = ({"delivery-" + "a" * 32, later} - {first[0]["delivery_id"]}).pop()
            self.assertEqual(PD.read(self.root, "sess-owner", left)["state"], "pending")
            second, _ = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual([record["delivery_id"] for record in second], [left])

    def test_prompt_pass_starts_no_work_after_six_seconds_of_the_hook(self):
        # b6 decision 2026-11-04 (HOOK-LATENCY 7-4): a prompt pass that reaches
        # a root after 6 s of the 10 s hook leaves it pending for the next
        # prompt, keeping 4 s for rendering and ACK. Fake clock, no sleeping.
        self._seed()
        delivery_id = "delivery-" + "a" * 32
        start = time.monotonic_ns()

        def prompt(elapsed_seconds):
            ticks = iter([start])  # the pass start; every later read is `elapsed`
            clock = SimpleNamespace(
                monotonic_ns=lambda: next(ticks, start + int(elapsed_seconds * 1e9)))
            output = io.StringIO()
            with mock.patch.object(HOOK, "resolve_agent_home", return_value=ROOT), \
                 patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
                 mock.patch.object(HOOK, "time", clock), \
                 contextlib.redirect_stdout(output):
                self.assertEqual(HOOK._process_session(
                    {"hook_event_name": "UserPromptSubmit", "cwd": str(ROOT)}, "sess-owner"), 0)
            return output.getvalue()

        self.assertEqual(prompt(6.5), "")
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["state"], "pending")
        delivered = json.loads(prompt(5.5))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("required_action=", delivered)
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["state"], "acked")

    def test_near_budget_24_member_batch_releases_whole_then_next_sweep_delivers(self):
        from types import SimpleNamespace
        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        jobs.touch()
        ids = ["delivery-" + f"{index:032x}" for index in range(24)]
        for index, delivery_id in enumerate(ids):
            attempt = f"att-batch-{index:02d}"
            self._seed(delivery_id=delivery_id, attempt_ids=[attempt],
                       row_revisions={attempt: f"revision-{index}"})

        def batch_for(_jobs, record, **_kwargs):
            info = jobs.stat()
            return {"delivery_ids": tuple(ids), "held": False,
                    "registry_path": str(jobs),
                    "registry_signature": (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns),
                    "seed_identity": (record["delivery_id"], record["receipt_digest"],
                                      tuple(record["attempt_ids"]), record["recipient_digest"])}

        addressed = {**PD.read(self.root, "sess-owner", ids[0]),
                     SWEEP.STORAGE_KEY: "sess-owner"}
        def invoke(clock_values):
            clock = iter(clock_values)
            with mock.patch.object(SWEEP, "record_jobs", return_value=jobs), \
                 mock.patch("dispatch_notice_state.resolve_delivery_batch", side_effect=batch_for), \
                 mock.patch("dispatch_notice_state.keep_claim", return_value=True), \
                 mock.patch("dispatch_supervision.continue_for_parent", return_value=None), \
                 mock.patch.object(SWEEP, "addressed_records", return_value=(SWEEP.AddressedRecords([addressed]), 24)), \
                 mock.patch.object(SWEEP, "_append_self_instrumentation"), \
                 mock.patch.object(SWEEP, "time", SimpleNamespace(
                     monotonic_ns=lambda: next(clock, clock_values[-1]))):
                return SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")

        first, _ = invoke([0, 0, 0, 7_000_000_000])
        self.assertEqual(first, [])
        self.assertTrue(all(PD.read(self.root, "sess-owner", delivery_id)["state"] == "pending"
                            for delivery_id in ids))
        second, _ = invoke([0, 0, 0, 1_000_000_000])
        self.assertEqual(len(second), 24)
        self.assertEqual({record["delivery_id"] for record in second}, set(ids))

    def test_sessionstart_activation_leaves_one_recovery_request_to_hook_finally(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(HOOK, "resolve_agent_home", return_value=ROOT), \
             patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
             mock.patch.object(HOOK, "activate", return_value=[]) as activate, \
             mock.patch.object(HOOK, "request_obligation_reconciliation") as request, \
             mock.patch("sys.stdin", io.StringIO(json.dumps({
                 "session_id": "sess-owner", "hook_event_name": "SessionStart",
             }))), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(HOOK.main(), 0)
        activate.assert_called_once_with(self.root, HOOK.RECIPIENT_KIND, "sess-owner",
                                         request_recovery=False, notice_context=mock.ANY)
        request.assert_called_once_with(lifecycle_root=ROOT)
        self.assertEqual(output.getvalue(), "")

    def test_cli_activation_root_failure_still_requests_detached_recovery(self):
        with mock.patch.object(SWEEP, "_state_roots", side_effect=OSError("fixture-roots-unreadable")), \
             mock.patch.object(SWEEP, "request_obligation_reconciliation") as request:
            with self.assertRaisesRegex(OSError, "fixture-roots-unreadable"):
                SWEEP.main(["activate", "--recipient-kind", "opencode-turn", "--session", "parent"])
        request.assert_called_once_with(lifecycle_root=ROOT)

    def test_claude_native_feedback_settles_exact_receipt_without_reexposure(self):
        self._native_feedback_settles(str(ROOT))

    def test_claude_native_feedback_settles_after_moving_to_a_subfolder(self):
        # The record stays where the session started; the hook's cwd is only where it is now.
        self._native_feedback_settles(str(ROOT / "sub" / "dir"))

    def test_claude_native_feedback_settles_after_moving_to_another_worktree(self):
        self._native_feedback_settles(str(Path(self._tmp.name) / "other-worktree"))

    def test_claude_native_feedback_settles_after_leaving_the_repository(self):
        self._native_feedback_settles("/")

    def _native_feedback_settles(self, cwd):
        import dispatch_recipient_receipt as recipient_receipt
        import claude_project_dir
        self._seed()
        did = "delivery-" + "a" * 32
        PD.claim(self.root, "sess-owner", did, claim_owner="async-rewake",
                 lease_seconds=30, require_generation_proof=False)
        PD.mark_sent_ambiguous(self.root, "sess-owner", did, claim_owner="async-rewake")
        current = PD.read(self.root, "sess-owner", did)
        marker = recipient_receipt.receipt_marker(current, "sess-owner")
        runtime_home = Path(self._tmp.name) / "claude-home" / uuid.uuid4().hex
        project = runtime_home / "projects" / claude_project_dir.encode_project_dir(str(ROOT))
        project.mkdir(parents=True)
        transcript = project / "sess-owner.jsonl"
        transcript.write_text(json.dumps({
            "type": "user", "sessionId": "sess-owner",
            "origin": {"kind": "task-notification", "producer": "session-task"},
            "promptSource": "system", "turnOrigin": "task_notification",
            "message": {"content": (
                "<task-notification><task-id>fixture</task-id>"
                "<summary>Stop hook feedback</summary>" + marker +
                "</task-notification>")},
        }) + "\n" + json.dumps(_claude_reply("sess-owner")) + "\n", encoding="utf-8")
        payload = {"hook_event_name": "UserPromptSubmit", "cwd": cwd,
                   "transcript_path": str(transcript)}
        output = io.StringIO()
        with mock.patch.object(HOOK, "resolve_agent_home", return_value=ROOT), \
             patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
             mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(runtime_home)}), \
             contextlib.redirect_stdout(output):
            self.assertEqual(HOOK._process_session(payload, "sess-owner"), 0)
        self.assertEqual(output.getvalue(), "")
        exact = PD.read(self.root, "sess-owner", did)
        self.assertEqual((exact["state"], exact["attempts"]), ("acked", 1))
        replay = io.StringIO()
        with mock.patch.object(HOOK, "resolve_agent_home", return_value=ROOT), \
             patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
             mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(runtime_home)}), \
             contextlib.redirect_stdout(replay):
            self.assertEqual(HOOK._process_session(payload, "sess-owner"), 0)
        self.assertEqual(replay.getvalue(), "")
        self.assertEqual(PD.read(self.root, "sess-owner", did)["attempts"], 1)

    def test_projected_parent_close_completion_is_delivered_with_its_stored_binding(self):
        import dispatch_recipient_receipt as recipient_receipt
        self._seed()
        did = "delivery-" + "a" * 32
        stored = PD.read(self.root, "sess-owner", did)
        with mock.patch("dispatch_notice_state.project_parent_close",
                        side_effect=_project_settled_close):
            records, _ = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual(len(records), 1)
        claimed = PD.read(self.root, "sess-owner", did)
        self.assertEqual(claimed["receipt"], stored["receipt"])
        self.assertEqual(records[0][SWEEP.IDENTITY_KEY],
                         PD.received_ack_identity(claimed, "sess-owner", did))
        text = SWEEP.delivery_context([(self.root, records)])
        self.assertIn("required_action=advance-completed", text)
        self.assertNotIn("inspect-done-failure", text)
        # The prompt carrier marks the same binding the rewake carrier renders
        # from the stored record, so either carrier's receipt settles the other.
        self.assertIn("\n" + recipient_receipt.receipt_marker(claimed, "sess-owner"), text)

    def test_prompt_carrier_delivers_and_acks_a_projected_parent_close_completion(self):
        import dispatch_recipient_receipt as recipient_receipt
        self._seed()
        did = "delivery-" + "a" * 32
        output = io.StringIO()
        with mock.patch.object(HOOK, "resolve_agent_home", return_value=ROOT), \
             patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
             mock.patch("dispatch_notice_state.project_parent_close",
                        side_effect=_project_settled_close), \
             contextlib.redirect_stdout(output):
            self.assertEqual(HOOK._process_session(
                {"hook_event_name": "UserPromptSubmit", "cwd": str(ROOT)}, "sess-owner"), 0)
        context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("required_action=advance-completed", context)
        acked = PD.read(self.root, "sess-owner", did)
        self.assertEqual(acked["state"], "acked")
        self.assertIn("\n" + recipient_receipt.receipt_marker(acked, "sess-owner"), context)

    def _seed(self, session_id="sess-owner", **overrides):
        receipt = overrides.pop("receipt", _receipt())
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs.log").touch()
        receipt["job_registry"] = str(self.root / "jobs.log")
        kwargs = dict(
            root=self.root,
            recipient_kind="claude-parent-runtime",
            recipient_key=session_id,
            delivery_id="delivery-" + "a" * 32,
            session_generation="",
            session_generation_supported="0",
            attempt_ids=["att-0000000000000000000000000000bbbb"],
            parent_attempt_id="att-0000000000000000000000000000aaaa",
            route_id="rt-example",
            route_node="execute",
            receipt=receipt,
            receipt_digest=PD._canonical_receipt_digest(receipt),
            row_revisions={"att-0000000000000000000000000000bbbb": "deadbeef"},
        )
        kwargs.update(overrides)
        return PD.create(**kwargs)

    def _release_via_cli(self, record, *, session_id="sess-owner"):
        item = {
            "root": str(self.root),
            "storage_key": record.get(SWEEP.STORAGE_KEY) or session_id,
            "delivery_id": record["delivery_id"],
            "claim_owner": record["claim_owner"],
            "immutable_identity": record.get(SWEEP.IDENTITY_KEY) or PD.received_ack_identity(
                record, record.get(SWEEP.STORAGE_KEY) or session_id, record["delivery_id"]),
        }
        output = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"records": [item]}))), \
                contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main([
                "release", "--recipient-kind", "claude-parent-runtime", "--session", session_id,
            ]), 0)
        return json.loads(output.getvalue())

    def test_empty_terminal_registry_uses_only_the_resolved_carrier_jobs_path(self):
        self.root.mkdir(parents=True, exist_ok=True)
        jobs=self.root/'jobs.log';jobs.touch()
        record={"receipt":{"job_registry":""}}
        with mock.patch("dispatch_contract.resolve_agent_home", return_value=self.root), \
             mock.patch("dispatch_contract.resolve_global_registry",
                        return_value=SimpleNamespace(path=jobs)):
            self.assertEqual(SWEEP.record_jobs(self.root, record), jobs.resolve())
            self.assertIsNone(SWEEP.record_jobs(self.root/'another-root', record))

    # -- 2026-08-29: Claude carrier 2 delivers (sweep_deliver / ack_delivered).

    def test_deliver_claims_pending_record_without_generation_proof(self):
        self._seed()
        records, count = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual(count, 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "claimed")
        self.assertEqual(records[0]["attempts"], 1)
        text = SWEEP._bounded_receipt_text(records[0])
        self.assertIn("delivery_id=delivery-" + "a" * 32, text)
        self.assertIn("attempt_id=att-0000000000000000000000000000bbbb", text)
        self.assertNotIn("job_registry", text)

    def test_deliver_then_ack_makes_record_terminal_and_silent_next_time(self):
        self._seed()
        records, _ = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual(SWEEP.ack_delivered(self.root, "sess-owner", records, acked_by="t"), 1)
        again, count = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual(count, 1)
        self.assertEqual(again, [])
        state = PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)["state"]
        self.assertEqual(state, "acked")

    def test_non_codex_ack_never_resolves_a_queue_endpoint(self):
        self._seed()
        claimed, _ = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        with mock.patch("codex_queue_dispatch.resolve_queue_socket") as resolve:
            self.assertEqual(SWEEP.ack_delivered(
                self.root, "sess-owner", claimed, acked_by="claude-hook"), 1)
        resolve.assert_not_called()
        self.assertEqual(PD.read(
            self.root, "sess-owner", claimed[0]["delivery_id"])["state"], "acked")

    def _native_batch_records(self, count=2, *, failed=False):
        serial = getattr(self, "_native_batch_serial", 0) + 1
        self._native_batch_serial = serial
        records = []
        for index in range(count):
            attempt = f"att-native-batch-{serial}-{index}"
            delivery_id = f"delivery-native-batch-{serial}-{index}"
            receipt = {"kind": "completion", "children": [{
                "attempt_id": attempt, "status": "done", "reason": "completed",
                "required_action": "advance-completed",
                "delivery_classification": "success",
            }], "job_registry": str(self.root / "jobs.log")}
            if failed:
                receipt["children"][0].update(
                    reason="terminal-failure-or-unclosed", required_action="inspect-done-failure",
                    delivery_classification="attention")
            record = PD.create(
                root=self.root, recipient_kind="codex-native-queue", recipient_key="sess-owner",
                delivery_id=delivery_id, session_generation="",
                session_generation_supported="0", attempt_ids=[attempt],
                parent_attempt_id="att-parent", route_id="rt-native-batch", route_node="execute",
                receipt=receipt, receipt_digest=PD._canonical_receipt_digest(receipt),
                row_revisions={attempt: "revision"})
            records.append(PD.claim(
                self.root, "sess-owner", delivery_id, claim_owner="native-batch-test",
                lease_seconds=30.0, jobs=self.root / "jobs.log"))
        return records

    def _ack_native_with_fake_queue(self, records, queue, *, failure=None):
        import codex_queue_delivery as delivery
        socket_path = Path("/tmp/fake-native-batch.sock")
        rpc_calls = []
        def rpc(_path, method, params, **_kwargs):
            rpc_calls.append((method, params))
            if method == "thread/queue/list":
                return {"data": list(queue)}
            if method == "thread/queue/delete":
                if failure == "delete-raise":
                    raise delivery.QueueDeliveryError("fake-delete-failure")
                if failure == "delete-false":
                    return {"deleted": False}
                queue[:] = [item for item in queue if item["id"] != params["queuedSubmissionId"]]
                return {"deleted": True}
            raise AssertionError(method)
        resolver = (mock.patch("codex_queue_dispatch.resolve_queue_socket",
                              side_effect=RuntimeError("resolve failed"))
                    if failure == "resolve-raise" else
                    mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value=socket_path))
        with resolver, \
             mock.patch.object(delivery, "DeliverySession") as session_type, \
             mock.patch.object(delivery, "_rpc", side_effect=rpc):
            session_type.return_value.__enter__.return_value = object()
            if failure == "connect-failure":
                session_type.return_value.__enter__.side_effect = delivery.QueueDeliveryError(
                    "fake-connect-failure")
            count = SWEEP.ack_delivered(self.root, "sess-owner", records, acked_by="native-test")
        return count, rpc_calls

    def test_ack_delivered_retires_fully_acked_batch_and_partial_batch_after_last_ack(self):
        import codex_queue_delivery as delivery
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs.log").touch()
        # Fully ACKed batch: the post-ACK drain sees no item.
        full = self._native_batch_records()
        body = delivery.native_batch_unit_body(self.root, "sess-owner", full)
        full_id = delivery.native_client_message_id(
            "sess-owner", [record["delivery_id"] for record in full], batch=True)
        queue = [{"id": "submission-full", "clientUserMessageId": full_id,
                  "input": [{"type": "text", "text": body, "text_elements": []}]}]
        count, calls = self._ack_native_with_fake_queue(full, queue)
        self.assertEqual(count, 2)
        self.assertEqual(queue, [])
        self.assertEqual([call[1]["threadId"] for call in calls], ["sess-owner", "sess-owner"])

        # One sibling ACK cannot remove the shared batch; the final ACK can.
        partial = self._native_batch_records()
        body = delivery.native_batch_unit_body(self.root, "sess-owner", partial)
        client_id = delivery.native_client_message_id(
            "sess-owner", [record["delivery_id"] for record in partial], batch=True)
        queue = [{"id": "submission-partial", "clientUserMessageId": client_id,
                  "input": [{"type": "text", "text": body, "text_elements": []}]}]
        count, calls = self._ack_native_with_fake_queue(partial[:1], queue)
        self.assertEqual(count, 1)
        self.assertEqual(len(queue), 1)
        self.assertEqual(calls[0][1]["threadId"], "sess-owner")
        count, calls = self._ack_native_with_fake_queue(partial[1:], queue)
        self.assertEqual(count, 1)
        self.assertEqual(queue, [])
        self.assertEqual(calls[-1][1]["threadId"], "sess-owner")

    def test_ack_retires_old_completion_body_for_single_and_sibling_items(self):
        import codex_queue_delivery as delivery
        from dispatch_completion_join import completion_followup_text

        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        jobs.touch()
        for batch in (False, True):
            with self.subTest(batch=batch):
                records = self._native_batch_records(count=2 if batch else 1, failed=True)
                attempts = [row["attempt_ids"][0] for row in records]
                rows = [_provider_failure_row(attempt) for attempt in attempts]

                def body():
                    if batch:
                        return delivery.native_batch_unit_body(self.root, "sess-owner", records)
                    receipt = records[0]["receipt"]
                    return delivery.native_completion_body("sess-owner", records, receipt,
                        completion_followup_text(receipt, jobs=str(jobs)))

                jobs.write_text("\n".join(rows) + "\n")
                shipped = body()
                jobs.write_text("".join(row + ",provider_failure_kind=cyberPolicy\n" for row in rows))
                self.assertNotIn("Provider failure for", shipped)
                self.assertIn("Provider failure for", body())
                client_id = delivery.native_client_message_id(
                    "sess-owner", [row["delivery_id"] for row in records], batch=batch)
                queue = [{"id": "old-body", "clientUserMessageId": client_id,
                          "input": [{"type": "text", "text": shipped}]}]
                count, calls = self._ack_native_with_fake_queue(records, queue)
                self.assertEqual(count, len(records))
                self.assertEqual(queue, [])
                self.assertEqual(calls[-1], ("thread/queue/delete", {
                    "threadId": "sess-owner", "queuedSubmissionId": "old-body"}))

    def test_ack_retires_refused_unit_leg_body_with_the_old_tail(self):
        # The body main delivered at 47729d417 ("Provider failure ... cyberPolicy." with the old
        # tail) must still be a retire candidate now that the tail wording changed.
        import codex_queue_delivery as delivery
        from dispatch_completion_join import completion_followup_text

        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        attempt = "att-refused-unit-leg"
        receipt = {"kind": "completion", "job_registry": str(jobs), "children": [{
            "attempt_id": attempt, "status": "done", "reason": "terminal-failure-or-unclosed",
            "required_action": "inspect-done-failure", "delivery_classification": "attention",
        }]}
        record = PD.create(
            root=self.root, recipient_kind="codex-native-queue", recipient_key="sess-owner",
            delivery_id="delivery-refused-unit", session_generation="",
            session_generation_supported="0", attempt_ids=[attempt],
            parent_attempt_id="att-parent", route_id="rt-unit", route_node="unit",
            receipt=receipt, receipt_digest=PD._canonical_receipt_digest(receipt),
            row_revisions={attempt: "revision"})
        jobs.write_text(_refused_unit_leg_row(self.root, attempt) + "\n")
        record = PD.claim(self.root, "sess-owner", record["delivery_id"],
                          claim_owner="refused-unit-test", lease_seconds=30.0,
                          jobs=jobs)
        current_followup = completion_followup_text(receipt, jobs=str(jobs))
        self.assertIn(f"Provider failure for {attempt} was cyberPolicy.", current_followup)
        self.assertIn(_REFUSED_TAIL_NEW, current_followup)
        delivered_followup = current_followup.replace(_REFUSED_TAIL_NEW, _REFUSED_TAIL_OLD)
        self.assertNotEqual(delivered_followup, current_followup)
        body = delivery.native_completion_body("sess-owner", [record], receipt, delivered_followup)
        client_id = delivery.native_client_message_id("sess-owner", [record["delivery_id"]])
        queue = [{"id": "refused-old-body", "clientUserMessageId": client_id,
                  "input": [{"type": "text", "text": body}]}]
        count, calls = self._ack_native_with_fake_queue([record], queue)
        self.assertEqual(count, 1)
        self.assertEqual(queue, [])
        self.assertEqual(calls[-1], ("thread/queue/delete", {
            "threadId": "sess-owner", "queuedSubmissionId": "refused-old-body"}))

    def test_ack_retirement_failures_preserve_ack_count_state_and_acknowledger(self):
        import codex_queue_delivery as delivery
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs.log").touch()
        for failure in ("delete-false", "delete-raise", "resolve-raise", "connect-failure"):
            record = self._native_batch_records(count=1)[0]
            body = delivery.native_batch_unit_body(self.root, "sess-owner", [record])
            client_id = delivery.native_client_message_id(
                "sess-owner", [record["delivery_id"]], batch=True)
            queue = [{"id": f"submission-{failure}", "clientUserMessageId": client_id,
                      "input": [{"type": "text", "text": body, "text_elements": []}]}]
            count, _calls = self._ack_native_with_fake_queue([record], queue, failure=failure)
            stored = PD.read(self.root, "sess-owner", record["delivery_id"])
            self.assertEqual(count, 1, failure)
            self.assertEqual(stored["state"], "acked", failure)
            self.assertEqual(stored["acked_by"], "native-test", failure)
            self.assertEqual(len(queue), 1, failure)

    def test_ack_retirement_preserves_edited_wrong_digest_and_duplicate_client_items(self):
        import codex_queue_delivery as delivery
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs.log").touch()
        for mutation, batch in itertools.product(
                ("edited-body", "words-first", "words-within", "words-last", "wrong-digest", "duplicate-client-id"),
                (True, False)):
            record = self._native_batch_records(count=1)[0]
            from dispatch_completion_join import completion_followup_text
            body = (delivery.native_batch_unit_body(self.root, "sess-owner", [record]) if batch else
                    delivery.native_completion_body("sess-owner", [record], record["receipt"], completion_followup_text(
                        record["receipt"], jobs=record["receipt"]["job_registry"])))
            client_id = delivery.native_client_message_id(
                "sess-owner", [record["delivery_id"]], batch=batch)
            if mutation == "edited-body":
                body += " edited"
            elif mutation == "words-first":
                body = "Do Y instead.\n" + body
            elif mutation == "words-within":
                at = body.index("HEARTING_RECEIPT_V1 ")
                body = body[:at] + "Please also summarize what remains.\n" + body[at:]
            elif mutation == "words-last":
                body += "\nDo Y instead."
            elif mutation == "wrong-digest":
                lines = body.splitlines()
                marker_index = next(i for i, line in enumerate(lines)
                                    if line.startswith("HEARTING_RECEIPT_V1 "))
                marker = lines[marker_index].split()
                marker[-1] = "0" * 64 if marker[-1] != "0" * 64 else "1" * 64
                lines[marker_index] = " ".join(marker)
                body = "\n".join(lines)
            item = {"id": f"submission-{mutation}", "clientUserMessageId": client_id,
                    "input": [{"type": "text", "text": body, "text_elements": []}]}
            queue = [item, dict(item, id=f"duplicate-{mutation}")] \
                if mutation == "duplicate-client-id" else [item]
            count, _calls = self._ack_native_with_fake_queue([record], queue)
            self.assertEqual(count, 1, mutation)
            self.assertTrue(queue, mutation)

    def test_two_carriers_recheck_after_exact_receipt_at_final_output_barrier(self):
        import dispatch_recipient_receipt as recipient_receipt
        self._seed()
        did = "delivery-" + "a" * 32
        first_reads = threading.Barrier(2)
        final_recheck = threading.Event()
        receipt_written = threading.Event()
        snapshots = []
        local = threading.local()
        marker = recipient_receipt.receipt_marker(
            PD.read(self.root, "sess-owner", did), "sess-owner")

        def observe(_root, storage, record):
            count = getattr(local, "reads", 0) + 1
            local.reads = count
            if count == 1:
                snapshots.append(PD.received_ack_identity(record, storage, did))
                first_reads.wait(timeout=5)
                return recipient_receipt.claude_feedback_evidence([], "sess-owner")
            final_recheck.set()
            if not receipt_written.wait(timeout=5):
                return None
            return recipient_receipt.claude_feedback_evidence([{
                "type": "user", "sessionId": "sess-owner",
                "summary": "Stop hook feedback", "message": {"content": marker},
            }, _claude_reply("sess-owner")], "sess-owner")

        results = [None, None]
        def carrier(index):
            results[index] = SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-owner",
                receipt_observer=observe)[0]

        threads = [threading.Thread(target=carrier, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        self.assertTrue(final_recheck.wait(timeout=5))
        # Native receipt is recorded after both carriers read the same exact
        # identity and before the winner's final output recheck is released.
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(snapshots[0], snapshots[1])
        receipt_written.set()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results, [[], []])
        current = PD.read(self.root, "sess-owner", did)
        self.assertEqual((current["state"], current["attempts"]), ("acked", 1))

    def test_deliver_retry_wait_survives_normal_release_and_new_recipient_progresses(self):
        self._seed(session_generation_supported="1")
        delivery_id = "delivery-" + "a" * 32
        now = time.time_ns()
        with mock.patch.object(PD.time, "time_ns", return_value=now):
            first, _ = SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-owner")
            self.assertEqual(len(first), 1)
            self.assertEqual(self._release_via_cli(first[0])["count"], 1)
        retry_path = PD.courier_retry_path(
            PD.record_path(self.root, "sess-owner", delivery_id))
        retry = json.loads(retry_path.read_text(encoding="utf-8"))["retry"]

        # Recalling the same recipient before its stored deadline cannot claim or emit again.
        with mock.patch.object(PD.time, "time_ns", return_value=retry["next_attempt_at_ns"] - 1):
            repeated, _ = SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual(repeated, [])
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["attempts"], 1)

        # A verified seat handover changes the actual recipient while keeping the same stored obligation.
        import dispatch_seat_handover as handover
        bound = frozenset({"att-0000000000000000000000000000bbbb"})
        with mock.patch.object(handover, "storage_recipients",
                               return_value=[("sess-owner", bound)]), \
                mock.patch.object(handover, "record_recipient_binding", return_value=("claude", "sess-new")), \
                mock.patch.object(PD.time, "time_ns", return_value=retry["next_attempt_at_ns"] - 1):
            handed, _ = SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-new")
        self.assertEqual(len(handed), 1)
        self.assertEqual(SWEEP.ack_delivered(
            self.root, "sess-new", handed, acked_by="new-recipient-consumed"), 1)
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["state"], "acked")

    def test_probe_retry_wait_survives_normal_release_recall_and_ack(self):
        self._seed(session_generation_supported="1")
        delivery_id = "delivery-" + "a" * 32
        now = time.time_ns()
        with mock.patch.object(PD.time, "time_ns", return_value=now):
            outcome, count = SWEEP.sweep(
                self.root, "claude-parent-runtime", "sess-owner", "generation-proof")
            self.assertEqual((outcome, count), ("claimed", 1))
            first = PD.read(self.root, "sess-owner", delivery_id)
            self.assertEqual(self._release_via_cli(first)["count"], 1)
        retry = json.loads(PD.courier_retry_path(
            PD.record_path(self.root, "sess-owner", delivery_id)
        ).read_text(encoding="utf-8"))["retry"]

        with mock.patch.object(PD.time, "time_ns", return_value=retry["next_attempt_at_ns"] - 1):
            outcome, count = SWEEP.sweep(
                self.root, "claude-parent-runtime", "sess-owner", "generation-proof")
        self.assertEqual((outcome, count), ("refused", 1))
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["attempts"], 1)

        with mock.patch.object(PD.time, "time_ns", return_value=retry["next_attempt_at_ns"] + 1):
            outcome, count = SWEEP.sweep(
                self.root, "claude-parent-runtime", "sess-owner", "generation-proof")
        self.assertEqual((outcome, count), ("claimed", 1))
        claimed = PD.read(self.root, "sess-owner", delivery_id)
        self.assertEqual(SWEEP.ack_delivered(
            self.root, "sess-owner", [claimed], acked_by="probe-recipient-consumed"), 1)
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["state"], "acked")

    def test_deliver_reclaims_sent_ambiguous_record_only_after_lease_expiry(self):
        # The async rewake carrier leaves a record sent-ambiguous; a lost wake
        # must be re-deliverable by the sweep once the lease has expired.
        self._seed()
        first = PD.claim(
            self.root, "sess-owner", "delivery-" + "a" * 32,
            claim_owner="rewake:1", lease_seconds=60.0,
        )
        PD.mark_sent_ambiguous(
            self.root, "sess-owner", "delivery-" + "a" * 32, claim_owner="rewake:1"
        )
        early, _ = SWEEP.sweep_deliver(
            self.root, "claude-parent-runtime", "sess-owner", now_ns=first["claim_deadline_ns"] - 1
        )
        self.assertEqual(early, [])
        late, _ = SWEEP.sweep_deliver(
            self.root, "claude-parent-runtime", "sess-owner", now_ns=first["claim_deadline_ns"] + 1
        )
        self.assertEqual(len(late), 1)
        self.assertEqual(late[0]["attempts"], 2)

    def test_deliver_takes_over_a_claim_made_before_a_reboot_at_once(self):
        # A carrier claims 30 s at 80 h of uptime and the host reboots. The next boot
        # reads that deadline as 80 h away; the first sweep must not wait for it.
        for kind, session in (("claude-parent-runtime", "sess-claude"), ("opencode-turn", "sess-opencode")):
            for state in ("claimed", "sent-ambiguous"):
                delivery_id = "delivery-" + ("a" if state == "claimed" else "b") * 32
                with self.subTest(kind=kind, state=state):
                    self._seed(session, recipient_kind=kind, delivery_id=delivery_id)
                    with mock.patch.object(PD.time, "monotonic_ns",
                                           return_value=time.monotonic_ns() + 80 * 3600 * 10**9):
                        PD.claim(self.root, session, delivery_id, claim_owner="rewake:1", lease_seconds=30)
                    if state == "sent-ambiguous":
                        PD.mark_sent_ambiguous(self.root, session, delivery_id, claim_owner="rewake:1")
                    delivered, _ = SWEEP.sweep_deliver(self.root, kind, session)
                    self.assertEqual([row["delivery_id"] for row in delivered], [delivery_id])
                    self.assertEqual(SWEEP.ack_delivered(self.root, session, delivered, acked_by="fixture"), 1)

    def test_deliver_ignores_foreign_session_and_foreign_recipient_kind(self):
        self._seed()
        self.assertEqual(
            SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-other"), ([], 0)
        )
        records, count = SWEEP.sweep_deliver(self.root, "codex-stop-hook", "sess-owner")
        self.assertEqual((records, count), ([], 1))

    def test_standalone_notice_delivers_without_a_registry_binding(self):
        from session_notice import notify

        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        jobs.touch()
        with mock.patch("dispatch_contract.resolve_global_registry",
                        return_value=SimpleNamespace(path=self.root / "elsewhere" / "jobs.log")):
            notice = notify("claude", "sess-owner", key="run-finished",
                            subject="compute run host-1", text="finished with exit 0",
                            jobs=jobs)
            claimed, count = SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-owner")

        self.assertEqual(count, 1)
        self.assertEqual([record["delivery_id"] for record in claimed], [notice["delivery_id"]])
        self.assertEqual(SWEEP.ack_delivered(self.root, "sess-owner", claimed, acked_by="test"), 1)
        self.assertEqual(SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")[0], [])

    def test_succession_only_notice_is_delivered_and_acked_under_its_original_key(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        from session_notice import notify

        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        jobs.touch()
        os.environ["AGENT_DISPATCH_JOBS"] = str(jobs)
        seat = tidy.Seat("pane", "succession-only-seat", pane="w1:pSuccession", harness="claude")
        ledger = tidy._ledger_path(seat)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        tidy._append_ledger_entry(seat, {
            "event": "succession", "source": "tidy-clear", "harness": "claude",
            "from": {"harness": "claude", "sid": "sess-old"}, "sid": "sess-new", "ts": 1,
        })
        notice = notify("claude", "sess-old", key="succession-notice", subject="run finished",
                        text="exit 0", jobs=jobs)
        self.assertIsNotNone(notice)
        with mock.patch.object(handover, "pane_seat", return_value=seat):
            records, count = SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-new")
            self.assertEqual(count, 1)
            self.assertEqual([record["delivery_id"] for record in records], [notice["delivery_id"]])
            self.assertEqual(records[0][SWEEP.STORAGE_KEY], "sess-old")
            self.assertEqual(SWEEP.ack_delivered(
                self.root, "sess-new", records, acked_by="successor-consumed"), 1)
            self.assertEqual(SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-new")[0], [])
        self.assertEqual(PD.read(self.root, "sess-old", notice["delivery_id"])["state"], "acked")
        self.assertIsNone(PD.read(self.root, "sess-new", notice["delivery_id"]))

    def test_a_successor_at_the_same_pane_receives_the_stored_record_and_acks_it_under_the_old_key(self):
        # After a /clear the record stays stored (and acked) under the registered parent; the
        # handover binds only the attempts it names to the new session.
        import dispatch_seat_handover as handover
        from unittest import mock
        self._seed(session_id="sess-old")
        self._seed(session_id="sess-old", delivery_id="delivery-" + "b" * 32,
                   attempt_ids=["att-0000000000000000000000000000cccc"],
                   row_revisions={"att-0000000000000000000000000000cccc": "beef"})
        bound = frozenset({"att-0000000000000000000000000000bbbb"})
        with mock.patch.object(handover, "storage_recipients",
                               return_value=[("sess-new", None), ("sess-old", bound)]), \
                mock.patch.object(handover, "record_recipient_binding",
                                  side_effect=lambda record, _storage, **_kwargs:
                                  ("claude", "sess-new" if set(record.get("attempt_ids") or ()) <= bound
                                  else "sess-old")):
            records, count = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-new")
            self.assertEqual([r["delivery_id"] for r in records], ["delivery-" + "a" * 32])
            self.assertEqual(count, 2)                                  # both are seen; only the bound one is taken
            self.assertEqual(SWEEP.ack_delivered(self.root, "sess-new", records, acked_by="t"), 1)
        self.assertEqual(PD.read(self.root, "sess-old", "delivery-" + "a" * 32)["state"], "acked")
        self.assertEqual(PD.read(self.root, "sess-old", "delivery-" + "b" * 32)["state"], "pending")
        self.assertIsNone(PD.read(self.root, "sess-new", "delivery-" + "a" * 32))

    def test_real_clear_handover_delivers_late_and_aggregate_records_from_the_original_store(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        import pane_ownership

        jobs = self.root / "jobs.log"
        self.root.mkdir(parents=True, exist_ok=True)
        jobs.touch()
        selected = [
            "att-0000000000000000000000000000bbbb",
            "att-0000000000000000000000000000cccc",
        ]
        foreign = "att-0000000000000000000000000000dddd"

        def append_attempt(attempt, status="running", *, route="rt-sweep", digest="sha256:sweep",
                           node="execute"):
            metadata = {
                "attempt_id": attempt,
                "parent_sid": "sess-old",
                "parent_harness": "claude",
                "dispatch_depth": "1",
                "worker_type": "frame",
                "route_id": route,
                "route_hash": digest,
                "route_node": node,
            }
            with jobs.open("a", encoding="utf-8") as handle:
                handle.write("now\t" + status + "\t/w\t/w\ttask\t" +
                             ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n")
            return metadata

        append_attempt(selected[0])
        self._seed(session_id="sess-old", delivery_id="delivery-" + "a" * 32,
                   attempt_ids=[selected[0]], row_revisions={selected[0]: "old"})

        pane = "w1:pOld"
        old_environment = {
            "AGENT_DISPATCH_JOBS": str(jobs),
            "CLAUDE_SESSION_ID": "sess-old",
            "HERDR_PANE_ID": pane,
        }
        with mock.patch.dict(os.environ, old_environment, clear=False), \
             mock.patch.object(pane_ownership, "verified_pane", side_effect=lambda value, *a, **kw: value or ""):
            seat = tidy.resolve_seat("claude", str(self.root), os.environ, sid="sess-old")
            with tidy.seat_lock(seat.key):
                tidy.record_event(seat, "claude", "sess-old", "start", cwd=str(self.root))
                self.assertEqual(handover.write_snapshot_locked(
                    seat, "claude", "sess-old", jobs=jobs), 1)

            # A same-key attempt registered after the initial snapshot is refreshed
            # by the actual confirmed-start hook.
            append_attempt(selected[1])
            append_attempt(foreign, route="rt-other", digest="sha256:other", node="unrelated")
            os.environ["CLAUDE_SESSION_ID"] = "sess-new"
            tidy.run_hook("claude", "start", "sess-new", source="clear", cwd=str(self.root))

            snapshot = handover.read_snapshot(seat.key)
            ledger = handover.handover_rows(seat)
            expected = {(selected[0], "sess-old"), (selected[1], "sess-old")}
            self.assertEqual({(b["attempt"], b["parent"]) for b in snapshot["bindings"]}, expected)
            self.assertEqual({(b["attempt"], b["parent"]) for b in ledger[0]["bindings"]}, expected)

            # One completion is already pending before clear; the second is a late
            # completion materialized afterward.  A selected-only aggregate is
            # accepted, while an aggregate containing an unrelated attempt is refused.
            self._seed(session_id="sess-old", delivery_id="delivery-" + "b" * 32,
                       attempt_ids=[selected[1]], row_revisions={selected[1]: "late"})
            self._seed(session_id="sess-old", delivery_id="delivery-" + "c" * 32,
                       attempt_ids=selected, row_revisions={selected[0]: "old", selected[1]: "late"})
            self._seed(session_id="sess-old", delivery_id="delivery-" + "d" * 32,
                       attempt_ids=[selected[0], foreign], row_revisions={selected[0]: "old", foreign: "foreign"})

            addressed, count = SWEEP.addressed_records(self.root, "claude-parent-runtime", "sess-new")
            self.assertEqual(count, 4)
            # An eligible, unbound depth-1 attempt follows the confirmed chain too;
            # its record is still claimed and acked under its original storage SID.
            self.assertEqual({record["delivery_id"] for record in addressed}, {
                "delivery-" + "a" * 32, "delivery-" + "b" * 32,
                "delivery-" + "c" * 32, "delivery-" + "d" * 32,
            })
            records, sweep_count = SWEEP.sweep_deliver(
                self.root, "claude-parent-runtime", "sess-new")
            self.assertEqual(sweep_count, 4)
            self.assertEqual({record["delivery_id"] for record in records}, {
                "delivery-" + "a" * 32, "delivery-" + "b" * 32,
                "delivery-" + "c" * 32, "delivery-" + "d" * 32,
            })
            self.assertEqual({record[SWEEP.STORAGE_KEY] for record in records}, {"sess-old"})
            self.assertEqual(SWEEP.ack_delivered(self.root, "sess-new", records, acked_by="clear-12-test"), 4)
            self.assertEqual(SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-new")[0], [])

        for suffix in "abcd":
            stored = PD.read(self.root, "sess-old", "delivery-" + suffix * 32)
            self.assertEqual(stored["state"], "acked")
            self.assertIsNone(PD.read(self.root, "sess-new", stored["delivery_id"]))
        self.assertEqual(PD.read(self.root, "sess-old", "delivery-" + "d" * 32)["state"], "acked")

    def test_without_a_handover_another_session_still_receives_nothing(self):
        self._seed(session_id="sess-old")
        self.assertEqual(SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-new"), ([], 0))
        self.assertEqual(PD.read(self.root, "sess-old", "delivery-" + "a" * 32)["state"], "pending")

    def test_hook_injects_additional_context_and_acks(self):
        self._seed()
        output = io.StringIO()
        with mock.patch.object(HOOK, "resolve_agent_home", return_value=self.root.parent), \
             patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
             mock.patch.object(HOOK, "request_obligation_reconciliation"), \
             mock.patch("sys.stdin", io.StringIO(json.dumps({
                 "session_id": "sess-owner", "hook_event_name": "UserPromptSubmit",
             }))), contextlib.redirect_stdout(output):
            self.assertEqual(HOOK.main(), 0)
        payload = json.loads(output.getvalue())
        context = payload["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(payload["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("att-0000000000000000000000000000bbbb", context)
        self.assertNotIn("Harvest each attempt", context)
        self.assertIn("Act on each required_action", context)
        state = PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)["state"]
        self.assertEqual(state, "acked")

    def test_reconnect_request_uses_detached_common_recovery_entry(self):
        with mock.patch.object(peer_obligations.subprocess, "Popen") as launch:
            REQUEST_RECONNECT(lifecycle_root=ROOT)
        command = launch.call_args.args[0]
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(Path(command[1]), ROOT / "utilities/peer-steward.py")
        self.assertEqual(command[2:], ["__ensure-obligations", "--lifecycle-root", str(ROOT)])
        self.assertEqual(launch.call_args.kwargs["cwd"], str(ROOT))
        self.assertEqual(launch.call_args.kwargs["env"], os.environ.copy())
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        self.assertTrue(launch.call_args.kwargs["close_fds"])
        self.assertIs(launch.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(launch.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(launch.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_user_prompt_flushes_real_pipe_before_ack_and_finishes_with_slow_recovery(self):
        self._seed()
        fixture = self.root.parent / "slow-recovery-fixture.py"
        gate = self.root.parent / "allow-ack"
        ack_entered = self.root.parent / "ack-entered"
        child_pid_file = self.root.parent / "recovery-child.pid"
        fixture.write_text(
            "import json,os,time\n"
            "open(os.environ['SLOW_RECOVERY_PID'],'w').write(str(os.getpid()))\n"
            "time.sleep(.05)\n"
            "env_path=os.environ['SLOW_RECOVERY_ENV']\n"
            "with open(env_path+'.tmp','w') as stream: json.dump({k:os.environ.get(k) for k in "
            "('AGENT_DISPATCH_JOBS','HARNESS_STATE_ROOT','AGENT_PEER_LEDGER_ROOT','XDG_STATE_HOME','AGENT_HOME','FIXTURE_LIFECYCLE_ROOT')},stream)\n"
            "os.replace(env_path+'.tmp',env_path)\n"
            "time.sleep(15)\n",
            encoding="utf-8",
        )
        harness = self.root.parent / "run-hook-fixture.py"
        harness.write_text(
            "import importlib.util,json,os,subprocess,sys,time\n"
            "from pathlib import Path\n"
            f"root=Path({str(ROOT)!r}); hook_path=root/'hooks/dispatch-session-sweep.py'\n"
            "sys.path.insert(0,str(root/'utilities'))\n"
            "spec=importlib.util.spec_from_file_location('fixture_hook',hook_path); hook=importlib.util.module_from_spec(spec); spec.loader.exec_module(hook)\n"
            "fixture=Path(os.environ['SLOW_RECOVERY_SCRIPT'])\n"
            "def request(*,lifecycle_root=None):\n"
            " env=os.environ.copy(); env['FIXTURE_LIFECYCLE_ROOT']=str(lifecycle_root)\n"
            " p=subprocess.Popen([sys.executable,str(fixture)],env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True,start_new_session=True)\n"
            " Path(os.environ['SLOW_RECOVERY_PID_FILE']).write_text(str(p.pid))\n"
            " p.returncode=0\n"
            "hook.request_obligation_reconciliation=request\n"
            "hook.resolve_agent_home=lambda:Path(os.environ['FIXTURE_AGENT_HOME'])\n"
            "hook.dispatch_state_roots=lambda _home:(Path(os.environ['FIXTURE_DISPATCH_ROOT']),)\n"
            "real_ack=hook.ack_delivered\n"
            "def ack(*args,**kwargs):\n"
            " time.sleep(.05)\n"
            " Path(os.environ['ACK_ENTERED']).write_text(str(time.monotonic_ns()))\n"
            " deadline=time.monotonic()+5\n"
            " while not Path(os.environ['ACK_GATE']).exists() and time.monotonic()<deadline: time.sleep(.005)\n"
            " result=real_ack(*args,**kwargs)\n"
            " Path(os.environ['ACK_COMMITTED']).write_text(str(time.monotonic_ns()))\n"
            " return result\n"
            "hook.ack_delivered=ack\n"
            "sys.stdin=__import__('io').StringIO(json.dumps({'session_id':'sess-owner','hook_event_name':'UserPromptSubmit'}))\n"
            "raise SystemExit(hook.main())\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update({
            "FIXTURE_AGENT_HOME": str(self.root.parent),
            "FIXTURE_DISPATCH_ROOT": str(self.root),
            "AGENT_HOME": str(ROOT),
            "SLOW_RECOVERY_SCRIPT": str(fixture),
            "SLOW_RECOVERY_PID_FILE": str(child_pid_file),
            "SLOW_RECOVERY_PID": str(self.root.parent / "slow-recovery.pid"),
            "SLOW_RECOVERY_ENV": str(self.root.parent / "slow-recovery-env.json"),
            "ACK_GATE": str(gate),
            "ACK_ENTERED": str(ack_entered),
            "ACK_COMMITTED": str(self.root.parent / "ack-committed"),
        })
        started = time.monotonic()
        hook_process = subprocess.Popen(
            [sys.executable, str(harness)], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        child_pid = None
        try:
            fd = hook_process.stdout.fileno()
            collected = bytearray()
            deadline = started + 5
            while b"\n" not in collected and time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    collected.extend(chunk)
            self.assertIn(b"\n", collected, "hook output did not reach the pipe promptly")
            output_at = time.monotonic()
            output_line = bytes(collected).split(b"\n", 1)[0] + b"\n"
            output_payload = json.loads(output_line)
            self.assertEqual(output_payload["hookSpecificOutput"]["hookEventName"],
                             "UserPromptSubmit")
            self.assertIn("att-0000000000000000000000000000bbbb",
                          output_payload["hookSpecificOutput"]["additionalContext"])
            # Flush can wake this reader before the hook enters ACK.
            # The fixture delay exercises that scheduler boundary explicitly.
            while not ack_entered.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(ack_entered.exists(), "hook did not reach its ACK call")
            self.assertEqual(PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)["state"],
                             "claimed", "ACK state changed before the pipe reader received output")
            gate.touch()
            deadline = min(time.monotonic() + 5, started + 10.0)
            while not child_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(child_pid_file.exists(), "recovery request did not follow the ACK")
            child_pid = int(child_pid_file.read_text())
            tail, err = hook_process.communicate(
                timeout=min(8.0, max(0.001, started + 10.0 - time.monotonic())))
            hook_exit_at = time.monotonic()
            elapsed = hook_exit_at - started
            self.assertEqual(hook_process.returncode, 0, err.decode("utf-8", "replace"))
            self.assertLess(elapsed, 10.0, f"output, ACK, and hook exit took {elapsed:.3f}s")
            ack_at = int(Path(env["ACK_COMMITTED"]).read_text()) / 1_000_000_000
            self.assertLess(output_at, ack_at, "ACK committed before pipe output arrived")
            self.assertLess(ack_at, hook_exit_at, "hook exited before the exact ACK committed")
            self.assertLess(output_at - started, 10.0)
            self.assertLess(ack_at - started, 10.0)
            self.assertLess(hook_exit_at - started, 10.0)
            self.assertEqual(PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)["state"],
                             "acked")
            self.assertTrue(tail == b"" or tail.endswith(b"\n"))
            self.assertTrue(self._pid_alive(child_pid), "slow recovery did not outlive hook exit")
            # Detached startup is independent of the completed hook's latency.
            # Atomic publication makes existence a complete-payload signal.
            child_env_path = self.root.parent / "slow-recovery-env.json"
            deadline = time.monotonic() + 5
            while not child_env_path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(child_env_path.exists(), "slow recovery did not publish its environment")
            child_env = json.loads(child_env_path.read_text())
            self.assertEqual(child_env, {
                "AGENT_DISPATCH_JOBS": env["AGENT_DISPATCH_JOBS"],
                "HARNESS_STATE_ROOT": env["HARNESS_STATE_ROOT"],
                "AGENT_PEER_LEDGER_ROOT": env["AGENT_PEER_LEDGER_ROOT"],
                "XDG_STATE_HOME": env["XDG_STATE_HOME"],
                "AGENT_HOME": env["AGENT_HOME"],
                "FIXTURE_LIFECYCLE_ROOT": str(ROOT),
            })
        finally:
            if hook_process.poll() is None:
                hook_process.kill()
                hook_process.wait(timeout=3)
            for stream in (hook_process.stdout, hook_process.stderr):
                stream.close()
            if child_pid is None and child_pid_file.exists():
                child_pid = int(child_pid_file.read_text())
            if child_pid is not None:
                try:
                    os.kill(child_pid, 15)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 2
                while self._pid_alive(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.02)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def test_reconnect_is_requested_without_a_delivery_projection(self):
        self.root.mkdir(parents=True, exist_ok=True)
        output = io.StringIO()
        with mock.patch.object(HOOK, "resolve_agent_home", return_value=self.root.parent), \
             patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
             mock.patch.object(HOOK, "sweep_deliver", return_value=([], 0)), \
             mock.patch.object(HOOK, "request_obligation_reconciliation") as request, \
             mock.patch("sys.stdin", io.StringIO(json.dumps({
                 "session_id": "worker-session", "hook_event_name": "UserPromptSubmit",
             }))), contextlib.redirect_stdout(output):
            self.assertEqual(HOOK.main(), 0)
        request.assert_called_once_with(lifecycle_root=ROOT)
        self.assertEqual(output.getvalue(), "")

    def test_startup_and_resume_context_never_ack_or_take_a_delivery_lease(self):
        self._seed()
        before = PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)
        for source in ("startup", "resume"):
            output = io.StringIO()
            with mock.patch.object(HOOK, "resolve_agent_home", return_value=self.root.parent), \
                 patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)), \
                 mock.patch.object(HOOK, "request_obligation_reconciliation"), \
                 mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "sess-owner",
                     "hook_event_name": "SessionStart", "source": source}))), \
                 contextlib.redirect_stdout(output):
                self.assertEqual(HOOK.main(), 0)
            self.assertIn("att-0000000000000000000000000000bbbb", output.getvalue())
            self.assertEqual(PD.read(self.root, "sess-owner", before["delivery_id"]), before)
        self.test_hook_injects_additional_context_and_acks()

    def test_all_carriers_activate_without_claiming_and_reconnect_exact_attempt_only(self):
        import peer_obligations
        for kind in ("claude-parent-runtime", "codex-native-queue", "opencode-turn"):
            with self.subTest(kind=kind):
                delivery = "delivery-" + {"claude-parent-runtime": "a", "codex-native-queue": "b",
                                          "opencode-turn": "c"}[kind] * 32
                self._seed(recipient_kind=kind, delivery_id=delivery)
                before = PD.read(self.root, "sess-owner", delivery)
                with mock.patch.object(peer_obligations, "retain_registered_completion") as retain:
                    records = SWEEP.activate(self.root, kind, "sess-owner")
                    self.assertEqual(len(records), 1)
                    retain.assert_called_once_with(self.root / "jobs.log",
                        "att-0000000000000000000000000000bbbb", "sess-owner", kind)
                    self.assertEqual(SWEEP.activate(self.root, kind, "other-session"), [])
                    self.assertEqual(retain.call_count, 1)
                self.assertEqual(PD.read(self.root, "sess-owner", delivery), before)

    def test_activation_preserves_an_explicit_registry_filename(self):
        import peer_obligations
        self._seed()
        jobs = self.root / "route-jobs.tsv"
        (self.root / "jobs.log").rename(jobs)
        path = PD.record_path(self.root, "sess-owner", "delivery-" + "a" * 32)
        record = json.loads(path.read_text())
        record["receipt"]["job_registry"] = str(jobs)
        path.write_text(json.dumps(record))
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs)}), \
                mock.patch.object(peer_obligations, "retain_registered_completion") as retain:
            SWEEP.activate(self.root, "claude-parent-runtime", "sess-owner")
            self.assertEqual(retain.call_args.args[0], jobs)
            self.assertEqual(SWEEP.record_jobs(self.root, {"receipt": {"kind": "human-gate"}}), jobs)
            self.assertIn(str(jobs), SWEEP.delivery_context([(self.root, [record])]))

    def test_codex_session_start_requests_recovery_without_rendering_or_consuming(self):
        self._seed(recipient_kind="codex-native-queue")
        bridge = _load("activation_codex_bridge", ROOT / "adapters/codex/hooks/sessionstart-lifecycle.py")
        import dispatch_contract, peer_obligations
        before = PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)
        out = io.StringIO()
        with mock.patch.object(bridge, "load_payload", return_value={"session_id": "sess-owner",
                "source": "resume"}), mock.patch.object(bridge, "is_worker_session", return_value=False), \
                mock.patch.object(bridge, "forget_shown_candidates"), \
                mock.patch("session_tidy.run_hook") as record, \
                patch_split(dispatch_contract, "dispatch_state_roots", return_value=[self.root]), \
                mock.patch.object(dispatch_contract, "resolve_agent_home", return_value=ROOT), \
                mock.patch.object(peer_obligations, "retain_registered_completion") as retain, \
                mock.patch.object(bridge, "request_lifecycle_recovery") as request, \
                mock.patch.dict(sys.modules, {"herdr_session_projection": SimpleNamespace(project=lambda *a, **k: None)}), \
                mock.patch.object(bridge.sys, "stdout", out):
            self.assertEqual(bridge.main(), 0)
        self.assertEqual(out.getvalue(), "")
        retain.assert_not_called()
        self.assertFalse(record.call_args.kwargs["render_context"])
        request.assert_called_once_with()
        self.assertEqual(PD.read(self.root, "sess-owner", before["delivery_id"]), before)

    # -- A-21: generation-unproven claim refused, state unchanged. ---------

    def test_a21_sentinel_record_refused_generation_unproven_state_unchanged(self):
        self._seed("sess-owner")
        outcome, count = SWEEP.sweep(
            self.root, "claude-parent-runtime", "sess-owner", "unsupported"
        )
        self.assertEqual((outcome, count), ("refused", 1))
        record = PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)
        self.assertEqual(record["state"], "pending")
        self.assertEqual(record["attempts"], 0)
        self.assertIsNone(record["claim_owner"])

    def test_a21_refusal_reason_is_generation_fence_not_absence(self):
        # Distinguishes carrier 2's refusal (generation fence, this test)
        # from carrier 1's refusal (incarnation-binding mismatch, covered in
        # hooks/dispatch_owner_rewake.test.py) per round 2 C-3.
        self._seed("sess-owner")
        with self.assertRaises(PD.PendingDeliveryError) as ctx:
            PD.claim(
                self.root, "sess-owner", "delivery-" + "a" * 32,
                claim_owner="probe", lease_seconds=30.0,
                require_generation_proof=True,
            )
        self.assertEqual(ctx.exception.reason, "pending-delivery-generation-unproven")

    # -- A47-8: claim_authority is per-claim, not sticky across a reclaim. -

    def test_a47_8_carrier_timeout_keeps_pending_then_sweep_acks(self):
        # A carrier-2 (sweep_deliver) claim that times out before ack is a
        # deliverer-unproven claim that never got consumed -- the next
        # sweep_deliver pass reclaims it back to pending (§13.34.1-(2): a
        # timed-out claim is not a stuck grade). A record whose session
        # later proves generation (session_generation_supported="1", unlike
        # A-21's real-world unsupported fixtures above) can then be claimed
        # and acked by carrier 1 (sweep) as generation-proven -- the grade
        # recorded is whichever claim actually won, not whatever claimed it
        # first.
        self._seed("sess-owner", session_generation_supported="1")
        delivery_id = "delivery-" + "a" * 32
        first, _ = SWEEP.sweep_deliver(self.root, "claude-parent-runtime", "sess-owner")
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["claim_authority"], "deliverer-unproven")
        # Timeout: never acked. Lease expires; reclaim releases it to pending.
        PD.reclaim(
            self.root, "sess-owner", delivery_id, now_ns=first[0]["claim_deadline_ns"] + 1,
        )
        released = PD.read(self.root, "sess-owner", delivery_id)
        self.assertEqual(released["state"], "pending")
        outcome, count = SWEEP.sweep(self.root, "claude-parent-runtime", "sess-owner", "proven")
        self.assertEqual((outcome, count), ("claimed", 1))
        claimed = PD.read(self.root, "sess-owner", delivery_id)
        self.assertEqual(claimed["state"], "claimed")
        self.assertEqual(claimed["claim_authority"], "generation-proven")
        acked = PD.ack(self.root, "sess-owner", delivery_id, acked_by="carrier-1")
        self.assertEqual(acked["state"], "acked")

    # -- A-11(i): different session_id -> different digest -> dir absent. --

    def test_a11_foreign_session_reads_zero_claims_zero(self):
        self._seed("sess-owner")
        outcome, count = SWEEP.sweep(
            self.root, "claude-parent-runtime", "sess-foreign", "unsupported"
        )
        self.assertEqual((outcome, count), ("refused", 0))
        self.assertFalse(
            PD.record_directory(self.root, "sess-foreign").is_dir()
        )

    # -- A-11(ii)/A-21 second incarnation: carrier 2 has no process binding, -
    # -- so a second incarnation of the *same* session_id is indistinguish- -
    # -- able from the first by digest; the generation fence refuses both. -

    def test_second_incarnation_same_session_id_still_refused_by_fence(self):
        self._seed("sess-owner")
        first = SWEEP.sweep(self.root, "claude-parent-runtime", "sess-owner", "unsupported")
        second = SWEEP.sweep(self.root, "claude-parent-runtime", "sess-owner", "unsupported")
        self.assertEqual(first, ("refused", 1))
        self.assertEqual(second, ("refused", 1))
        record = PD.read(self.root, "sess-owner", "delivery-" + "a" * 32)
        self.assertEqual(record["state"], "pending")
        self.assertEqual(record["attempts"], 0)

    # -- empty / absent directory: no entries, no exception. ---------------

    def test_no_records_for_session_returns_refused_zero(self):
        outcome, count = SWEEP.sweep(
            self.root, "claude-parent-runtime", "sess-empty", "unsupported"
        )
        self.assertEqual((outcome, count), ("refused", 0))

    # -- fail-open: an unreadable directory must not raise. -----------------

    def test_unreadable_directory_fails_open(self):
        self._seed("sess-locked")
        directory = PD.record_directory(self.root, "sess-locked")
        original_mode = directory.stat().st_mode
        try:
            os.chmod(directory, 0)
            if os.access(directory, os.R_OK):
                self.skipTest("running as a user that bypasses directory permissions")
            outcome, count = SWEEP.sweep(
                self.root, "claude-parent-runtime", "sess-locked", "unsupported"
            )
            self.assertEqual((outcome, count), ("refused", 0))
        finally:
            os.chmod(directory, original_mode)

    # -- self-instrumentation: observation only, never a gate. -------------

    def test_sweep_never_materializes_a_missing_root(self):
        # Regression: the legacy <agent-home>/.dispatch read-order root does
        # not exist for a packaged release; sweeping it must not create
        # `<release>/.dispatch/logs/` (that write made every superseded
        # release refuse pruning with delta-digest-mismatch).
        missing = Path(self._tmp.name) / "release" / ".dispatch"
        records, entries = SWEEP.sweep_deliver(missing, "claude-parent-runtime", "sess-missing")
        self.assertEqual((records, entries), ([], 0))
        self.assertFalse(missing.exists())
        self.assertFalse((Path(self._tmp.name) / "release").exists())

    def test_self_instrumentation_appends_one_line_per_sweep(self):
        self._seed("sess-owner")
        log_path = self.root / "logs" / SWEEP.LOG_FILENAME
        self.assertFalse(log_path.exists())
        SWEEP.sweep(self.root, "claude-parent-runtime", "sess-owner", "unsupported")
        self.assertTrue(log_path.is_file())
        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(set(payload), {"ts_ns", "elapsed_ns", "entries", "claimed"})
        self.assertEqual(payload["entries"], 1)
        self.assertEqual(payload["claimed"], 0)
        SWEEP.sweep(self.root, "claude-parent-runtime", "sess-owner", "unsupported")
        self.assertEqual(
            len(log_path.read_text(encoding="utf-8").splitlines()), 2
        )

class SweepBatchBoundaryTest(IsolatedRootMixin, unittest.TestCase):
    """Real registered groups; only semantic readiness and native observation are fake."""

    _seed = SweepTest._seed
    SID = "sess-owner"
    KIND = "claude-parent-runtime"

    def settle_batch(self, size=2):
        self.KIND = "opencode-turn"
        self.seed_batch(size)
        jobs = self.root / "jobs.log"
        jobs.write_text(jobs.read_text().replace("parent_harness=claude", "parent_harness=opencode"))
        for did in self.ids:
            path = PD.record_path(self.root, self.SID, did)
            raw = json.loads(path.read_text())
            raw["recipient_kind"] = self.KIND
            path.write_text(json.dumps(raw))
        records, _count = self.sweep()
        self.assertEqual(len(records), size)
        self.identities = [PD.received_ack_identity(self.read(did), self.SID, did) for did in self.ids]
        return {"text": SWEEP.delivery_context([(self.root, records)]), "records": [
            {"root": str(self.root), "storage_key": self.SID, "delivery_id": record["delivery_id"],
             "claim_owner": record["claim_owner"], "immutable_identity": identity}
            for record, identity in zip(records, self.identities)], "messages": []}

    def settle(self, handed, *, roots=None):
        output = io.StringIO()
        with mock.patch.object(SWEEP, "_state_roots", return_value=roots or [self.root]), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(handed))), \
                contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main(["settle", "--recipient-kind", self.KIND,
                                         "--session", self.SID]), 0)
        return json.loads(output.getvalue())

    def test_final_settle_holds_mixed_redirection_and_current_holder_recovers_original_key(self):
        import dispatch_seat_handover as handover
        for positions in ([0], [1], [0, 1]):
            with self.subTest(positions=positions):
                handed = self.settle_batch()
                seat = handover._st().Seat("pane", "settle-" + str(self._batch_serial))
                handover._st()._append_ledger_entry(seat, dict(event="handover", source="retire",
                    harness="opencode", sid="new-holder", **{"from": self.SID}, ts=1,
                    bindings=[handover.binding_of(self.root / "jobs.log", self.metas[i]) for i in positions]))
                result = self.settle(handed)
                self.assertEqual((result["records"], result["text"]), ([], ""))
                self.assertEqual([self.read(did)["state"] for did in self.ids], ["pending"] * 2)
                # Complete the handoff, then the existing sweep recovers the same group.
                handover._st()._append_ledger_entry(seat, dict(event="handover", source="retire",
                    harness="opencode", sid="new-holder", **{"from": self.SID}, ts=2,
                    bindings=[handover.binding_of(self.root / "jobs.log", meta) for meta in self.metas]))
                with self.retry_ready():
                    recovered, _ = self.sweep(session="new-holder")
                self.assertEqual([record["delivery_id"] for record in recovered], self.ids)
                self.assertEqual(SWEEP.ack_delivered(self.root, "new-holder", recovered,
                                                    acked_by="fixture-exact-receipt"), 2)
                self.assert_original()

    def test_final_settle_exact_receipt_precedes_unavailable_authority_and_ack_retry(self):
        import session_tidy as tidy
        handed = self.settle_batch()
        handed["messages"] = [{"info": {"sessionID": self.SID, "role": "user"},
                               "parts": [{"type": "text", "text": handed["text"]}]}]
        path = tidy._ledger_path(tidy.Seat("pane", "unavailable-final-settle"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{bad\n")
        with mock.patch.object(PD, "ack_received", side_effect=OSError("fixture ACK write failed")):
            first = self.settle(handed)
        self.assertEqual(first["received_ids"], self.ids)
        self.assertEqual((first["text"], first["records"], first["settled_count"]), ("", [], 0))
        second = self.settle(handed)
        self.assertEqual(second["settled_count"], 2)
        self.assertEqual([self.read(did)["state"] for did in self.ids], ["acked"] * 2)
        self.assert_original()

    def test_final_settle_resolves_each_records_original_registry_filename_and_root(self):
        import dispatch_seat_handover as handover
        for default in ("empty", "copied"):
            with self.subTest(default=default):
                self.seed_batch()
                old_root = self.root
                seeds = [self.read(did) for did in self.ids]
                self.root = old_root / "original-dispatch"
                self.root.mkdir()
                jobs = self.root / "retained-jobs.tsv"
                original_rows = (old_root / "jobs.log").read_text().replace(
                    "parent_harness=claude", "parent_harness=opencode")
                jobs.write_text(original_rows)
                default_jobs = old_root / "new-default-jobs.tsv"
                default_jobs.write_text(original_rows if default == "copied" else "")
                self.enterContext(mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(default_jobs)}))
                self.KIND = "opencode-turn"
                for seed in seeds:
                    body = {**seed["receipt"], "job_registry": str(jobs)}
                    PD.create(self.root, recipient_kind=self.KIND, recipient_key=self.SID,
                        delivery_id=seed["delivery_id"], session_generation="", session_generation_supported="0",
                        attempt_ids=seed["attempt_ids"], parent_attempt_id=seed["parent_attempt_id"],
                        route_id=seed["route_id"], route_node=seed["route_node"], receipt=body,
                        receipt_digest=PD._canonical_receipt_digest(body), row_revisions=seed["row_revisions"])
                claimed = PD.claim_ready_batch(self.root, self.SID, self.ids[0],
                    claim_owner="named-registry-carrier", lease_seconds=30, jobs=jobs)
                self.assertEqual(len(claimed), 2)
                handed = {"text": SWEEP.delivery_context([(self.root, [
                    {**record, SWEEP.STORAGE_KEY: self.SID} for record in claimed])]), "messages": [], "records": [
                    {"root": str(self.root), "storage_key": self.SID, "delivery_id": record["delivery_id"],
                     "claim_owner": record["claim_owner"], "immutable_identity": PD.received_ack_identity(
                         record, self.SID, record["delivery_id"])} for record in claimed]}
                self.assertEqual(len(self.settle(handed)["records"]), 2)
                self.assertEqual([record["delivery_id"] for record in SWEEP.addressed_records(
                    self.root, self.KIND, self.SID)[0]], self.ids)
                seat = handover._st().Seat("pane", "named-registry-" + default)
                handover._st()._append_ledger_entry(seat, dict(event="handover", source="retire",
                    harness="opencode", sid="new-holder", **{"from": self.SID}, ts=1,
                    bindings=[handover.binding_of(jobs, self.metas[0])]))
                self.assertEqual(handover.record_recipient_binding(self.read(self.ids[0]), self.SID,
                    harness="opencode", jobs=jobs), ("opencode", "new-holder"))
                self.assertEqual([record["delivery_id"] for record in SWEEP.addressed_records(
                    self.root, self.KIND, self.SID)[0]], self.ids[1:])
                settled = self.settle(handed)
                self.assertEqual((settled["text"], settled["records"]), ("", []))
                self.assertEqual([self.read(did)["state"] for did in self.ids], ["pending"] * 2)
                # An exact historical receipt still settles before unavailable
                # registry admission, even though its current holder moved.
                jobs.rename(jobs.with_suffix(".unavailable"))
                handed["messages"] = [{"info": {"sessionID": self.SID, "role": "user"},
                                       "parts": [{"type": "text", "text": handed["text"]}]}]
                received = self.settle(handed)
                self.assertEqual(received["received_ids"], self.ids)
                self.assertEqual(received["settled_count"], 2)

    def test_final_settle_holds_every_original_root_but_preserves_known_exact_receipts(self):
        handed = self.settle_batch(1)
        original = self.read(self.ids[0])
        other_root = self.root.parent / "other-dispatch"
        other_root.mkdir()
        other_jobs = other_root / "original-jobs.tsv"
        other_id = "delivery-other-original-root"
        other_jobs.write_text((self.root / "jobs.log").read_text().replace(self.ids[0], other_id))
        body = {**original["receipt"], "job_registry": str(other_jobs)}
        PD.create(other_root, recipient_kind=self.KIND, recipient_key=self.SID, delivery_id=other_id,
            session_generation="", session_generation_supported="0", attempt_ids=original["attempt_ids"],
            parent_attempt_id=original["parent_attempt_id"], route_id=original["route_id"],
            route_node=original["route_node"], receipt=body, receipt_digest=PD._canonical_receipt_digest(body),
            row_revisions=original["row_revisions"])
        other = PD.claim(other_root, self.SID, other_id, claim_owner="other-root-carrier",
                         lease_seconds=30, jobs=other_jobs)
        other_path = PD.record_path(other_root, self.SID, other_id)
        before = other_path.read_bytes()
        handed["text"] = SWEEP.delivery_context([
            (self.root, [{**original, SWEEP.STORAGE_KEY: self.SID}]),
            (other_root, [{**other, SWEEP.STORAGE_KEY: self.SID}])])
        handed["records"].append({"root": str(other_root), "storage_key": self.SID,
            "delivery_id": other_id, "claim_owner": other["claim_owner"],
            "immutable_identity": PD.received_ack_identity(other, self.SID, other_id)})
        # The later root observation omitted an original member. It cannot
        # authorize a partial new body or access/release the unadmitted root.
        result = self.settle(handed)
        self.assertEqual((result["text"], result["records"]), ("", []))
        self.assertIn(other_id, result["unknown_ids"])
        self.assertEqual(self.read(self.ids[0])["state"], "pending")
        self.assertEqual(other_path.read_bytes(), before)
        handed["messages"] = [{"info": {"sessionID": self.SID, "role": "user"},
                               "parts": [{"type": "text", "text": handed["text"]}]}]
        known = self.settle(handed)
        self.assertEqual(known["received_ids"], self.ids)
        self.assertEqual(self.read(self.ids[0])["state"], "acked")
        self.assertEqual(other_path.read_bytes(), before)
        recovered = self.settle(handed, roots=[self.root, other_root])
        self.assertEqual(set(recovered["received_ids"]), set(self.ids + [other_id]))
        self.assertEqual(PD.read(other_root, self.SID, other_id)["state"], "acked")

    def seed_batch(self, size=2):
        from route_identity import route_hash
        import dispatch_seat_handover as handover

        serial = getattr(self, "_batch_serial", 0) + 1
        self._batch_serial = serial
        base = Path(self._tmp.name) / f"case-{serial}"
        self.root = base / "dispatch"
        self.root.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(base / "state"),
            "AGENT_DISPATCH_JOBS": str(self.root / "jobs.log"),
        }))
        jobs = self.root / "jobs.log"
        jobs.touch()
        ids, metas = [], []
        for index in range(size):
            did = f"delivery-{serial:08x}{index:024x}"
            aid, rid = f"att-boundary-{serial}-{index}", f"rt-boundary-{serial}-{index}"
            route = {"route_id": rid, "parent_cycle_id": f"cycle-boundary-{serial}",
                     "nodes": [{"id": "frame"}]}
            route["route_hash"] = route_hash(route)
            path = self.root / f"{rid}.json"
            path.write_text(json.dumps(route), encoding="utf-8")
            meta = {"attempt_id": aid, "dispatch_depth": "1", "registered_worker": "1",
                    "worker_type": "frame", "parent_sid": self.SID, "parent_harness": "claude",
                    "delivery_intent": "1", "delivery_id": did, "failure_class": "pass",
                    "note": "completed-marker", "delivery_intent_at_ns": str(time.monotonic_ns()),
                    "launch_outcome": "reaped-before-publish", "route_file": str(path),
                    "route_id": rid, "route_hash": route["route_hash"], "route_node": "frame"}
            with jobs.open("a", encoding="utf-8") as handle:
                handle.write("2026-10-25T00:00:00Z\tdone\t/fixture/repo\t/fixture/wt\tfixture\t" +
                             ",".join(f"{key}={value}" for key, value in meta.items()) + "\n")
            receipt = _receipt(state="ready", parent_attempt_id="att-boundary-parent",
                               job_registry=str(jobs), delivery_classification="success",
                               children=[{"attempt_id": aid, "status": "done", "readiness": "ready",
                                          "required_action": "advance-completed",
                                          "delivery_classification": "success"}])
            self._seed(delivery_id=did, attempt_ids=[aid], parent_attempt_id="att-boundary-parent",
                       route_id=rid, route_node="frame", receipt=receipt,
                       row_revisions={aid: "fixture-revision"})
            ids.append(did)
            metas.append(meta)
        self.ids, self.metas = ids, metas
        self.identities = [PD.received_ack_identity(self.read(did), self.SID, did) for did in ids]
        handover._LINEAGE_GRAPH_CACHE.clear()
        from dispatch_notice_state import resolve_delivery_batch
        batch = resolve_delivery_batch(jobs, self.read(ids[0]), recipient_key=self.SID,
                                       delivery_root=self.root)
        self.assertFalse(batch["held"])
        self.assertEqual(batch["delivery_ids"], tuple(ids))
        return ids

    def read(self, did):
        return PD.read(self.root, self.SID, did)

    def move(self, indices, target="new-holder"):
        import dispatch_seat_handover as handover
        directory = Path(os.environ["XDG_STATE_HOME"]) / "hearting/session-tidy/sessions"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "boundary-retire.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "handover", "source": "retire", "harness": "claude",
                                     "sid": target, "from": {"harness": "claude", "sid": self.SID},
                                     "ts": time.monotonic_ns(), "bindings": [handover.binding_of(
                                         self.root / "jobs.log", self.metas[i]) for i in indices]}) + "\n")

    def sweep(self, observer=None, *, session=None, continuation=None):
        with mock.patch("dispatch_notice_state.keep_claim", return_value=True), \
             mock.patch("dispatch_seat_handover.pane_seat", return_value=SimpleNamespace(
                 kind="pane", key="fixture-boundary-seat")), \
             mock.patch("dispatch_supervision.continue_for_parent", side_effect=continuation or (
                 lambda *_a, **_k: None)):
            return SWEEP.sweep_deliver(self.root, self.KIND, session or self.SID,
                                       receipt_observer=observer)

    def later_observer(self, action, *, trigger=None, evidence=None):
        trigger = trigger or self.ids[-1]
        observed, acted = [], []
        def observe(_root, _storage, record):
            observed.append(record["delivery_id"])
            # The first seed observation is before the group claim. Only
            # mutate while the real common group owns all these records.
            if (record["delivery_id"] == trigger and not acted
                    and all(self.read(did)["state"] == "claimed" for did in self.ids)):
                acted.append(True)
                action()
            return evidence() if evidence else None
        return observe, observed, acted

    def retry_ready(self):
        # Advance only the courier's existing wall-clock retry interval.
        deadlines = []
        for did in self.ids:
            path = PD.courier_retry_path(PD.record_path(self.root, self.SID, did))
            deadlines.append(json.loads(path.read_text())["retry"]["next_attempt_at_ns"]
                             if path.exists() else 0)
        return mock.patch.object(PD.time, "time_ns", return_value=max(deadlines) + 1)

    def assert_original(self):
        for did, identity in zip(self.ids, self.identities):
            self.assertEqual(PD.received_ack_identity(self.read(did), self.SID, did), identity)
            self.assertIsNone(PD.read(self.root, "new-holder", did))

    def test_all_current_groups_and_singleton_keep_original_identities(self):
        for size in (1, 2, 4):
            with self.subTest(size=size):
                ids = self.seed_batch(size)
                records, count = self.sweep()
                self.assertEqual(count, size)
                self.assertEqual([r["delivery_id"] for r in records], ids)
                self.assertEqual([r[SWEEP.STORAGE_KEY] for r in records], [self.SID] * size)
                self.assertEqual([r[SWEEP.IDENTITY_KEY] for r in records], self.identities)
                self.assert_original()

    def test_native_observation_cannot_leave_any_group_position_stale(self):
        for size, target, trigger in ((1, 0, 0), (2, 0, 1), (2, 1, 0), (4, 0, 3), (4, 2, 3)):
            with self.subTest(size=size, target=target, trigger=trigger):
                ids = self.seed_batch(size)
                observe, observed, acted = self.later_observer(
                    lambda: self.move([target]), trigger=ids[trigger])
                records, count = self.sweep(observe)
                self.assertTrue(acted)
                self.assertIn(ids[trigger], observed)
                self.assertEqual(count, size)
                self.assertEqual(records, [])
                self.assertEqual([self.read(d)["state"] for d in ids], ["pending"] * size)
                self.assert_original()

    def test_continuation_change_holds_group_and_singleton_at_output(self):
        for size in (1, 3):
            with self.subTest(size=size):
                ids = self.seed_batch(size)
                acted = []
                def continuation(record, **_kwargs):
                    if record["delivery_id"] == ids[-1]:
                        acted.append(True)
                        self.move([0])
                records, _ = self.sweep(continuation=continuation)
                self.assertTrue(acted)
                self.assertEqual(records, [])
                self.assertEqual([self.read(d)["state"] for d in ids], ["pending"] * size)
                self.assert_original()

    def test_whole_group_recovers_for_current_recipient_after_late_handover(self):
        ids = self.seed_batch(3)
        observe, _observed, acted = self.later_observer(lambda: self.move(range(3)))
        self.assertEqual(self.sweep(observe)[0], [])
        self.assertTrue(acted)
        with self.retry_ready():
            self.assertEqual(self.sweep()[0], [])
            records, _ = self.sweep(session="new-holder")
        self.assertEqual([r["delivery_id"] for r in records], ids)
        self.assertEqual(SWEEP.ack_delivered(self.root, "new-holder", records,
                                            acked_by="fixture-received"), 3)
        self.assertEqual([self.read(d)["state"] for d in ids], ["acked"] * 3)
        self.assertEqual(self.sweep(session="new-holder")[0], [])
        self.assert_original()

    def test_late_native_evidence_settles_earlier_member_and_holds_remainder(self):
        import dispatch_recipient_receipt as receipt
        for ack_failure in (False, True):
            with self.subTest(ack_failure=ack_failure):
                ids = self.seed_batch(3)
                evidence = [None]
                def received():
                    evidence[0] = receipt.claude_feedback_evidence([{
                        "type": "user", "sessionId": self.SID, "summary": "Stop hook feedback",
                        "message": {"content": receipt.receipt_marker(self.read(ids[0]), self.SID)},
                    }, _claude_reply(self.SID)], self.SID)
                observe, _observed, acted = self.later_observer(received, evidence=lambda: evidence[0])
                with contextlib.ExitStack() as stack:
                    if ack_failure:
                        stack.enter_context(mock.patch.object(PD, "ack_received", side_effect=OSError("fixture ACK failure")))
                    records, _ = self.sweep(observe)
                self.assertTrue(acted)
                self.assertEqual(records, [])
                self.assertEqual([self.read(d)["state"] for d in ids],
                                 ["pending" if ack_failure else "acked", "pending", "pending"])
                with self.retry_ready():
                    remaining, _ = self.sweep(lambda *_a: evidence[0])
                self.assertEqual([r["delivery_id"] for r in remaining], ids[1:])
                self.assertEqual(self.read(ids[0])["state"], "acked")
                self.assert_original()

    def test_late_claim_owner_change_preserves_other_carrier_and_releases_remainder(self):
        ids = self.seed_batch(3)
        successor = []
        def transfer():
            current = self.read(ids[0])
            PD.reclaim(self.root, self.SID, ids[0], now_ns=current["claim_deadline_ns"] + 1)
            successor.append(PD.claim(self.root, self.SID, ids[0], claim_owner="other-carrier",
                                      lease_seconds=120, require_generation_proof=False))
        observe, _observed, acted = self.later_observer(transfer)
        self.assertEqual(self.sweep(observe)[0], [])
        self.assertTrue(acted)
        self.assertEqual(self.read(ids[0]), successor[0])
        self.assertEqual([self.read(d)["state"] for d in ids[1:]], ["pending", "pending"])
        self.assert_original()

    def test_historical_receipt_survives_late_claim_or_recipient_change(self):
        import dispatch_recipient_receipt as receipt
        for changed in ("recipient", "claim-owner", "lease"):
            with self.subTest(changed=changed):
                ids = self.seed_batch(3)
                evidence = [None]
                def received():
                    current = self.read(ids[0])
                    if changed == "recipient":
                        self.move([0])
                    elif changed == "claim-owner":
                        PD.reclaim(self.root, self.SID, ids[0], now_ns=current["claim_deadline_ns"] + 1)
                        PD.claim(self.root, self.SID, ids[0], claim_owner="other-carrier",
                                 lease_seconds=120, require_generation_proof=False)
                    else:
                        path = PD.record_path(self.root, self.SID, ids[0])
                        value = json.loads(path.read_text())
                        value["claim_deadline_ns"] = 0
                        path.write_text(json.dumps(value))
                    evidence[0] = receipt.claude_feedback_evidence([{
                        "type": "user", "sessionId": self.SID, "summary": "Stop hook feedback",
                        "message": {"content": receipt.receipt_marker(current, self.SID)},
                    }, _claude_reply(self.SID)], self.SID)
                observe, _observed, acted = self.later_observer(received, evidence=lambda: evidence[0])
                self.assertEqual(self.sweep(observe)[0], [])
                self.assertTrue(acted)
                self.assertEqual([self.read(d)["state"] for d in ids], ["acked", "pending", "pending"])
                self.assert_original()

    def test_later_observation_cannot_discard_an_already_observed_exact_receipt(self):
        import dispatch_recipient_receipt as receipt
        for later in ("unavailable", "empty", "foreign"):
            with self.subTest(later=later):
                ids = self.seed_batch(4)
                observed = []
                def observe(_root, _storage, record):
                    observed.append(record["delivery_id"])
                    if record["delivery_id"] == ids[2]:
                        return receipt.claude_feedback_evidence([{
                            "type": "user", "sessionId": self.SID, "summary": "Stop hook feedback",
                            "message": {"content": receipt.receipt_marker(self.read(ids[0]), self.SID)},
                        }, _claude_reply(self.SID)], self.SID)
                    if record["delivery_id"] == ids[3] and later != "unavailable":
                        return receipt.claude_feedback_evidence([], "foreign-session" if later == "foreign" else self.SID)
                    return None
                self.assertEqual(self.sweep(observe)[0], [])
                self.assertIn(ids[2], observed)
                self.assertIn(ids[3], observed)
                self.assertEqual([self.read(d)["state"] for d in ids], ["acked", "pending", "pending", "pending"])
                self.assert_original()

    def test_expired_or_invalid_late_lease_never_reaches_output(self):
        for deadline in (0, None, True, "future"):
            for size in (1, 3):
                with self.subTest(deadline=deadline, size=size):
                    ids = self.seed_batch(size)
                    def expire():
                        path = PD.record_path(self.root, self.SID, ids[0])
                        value = json.loads(path.read_text())
                        value["claim_deadline_ns"] = deadline
                        path.write_text(json.dumps(value))
                    observe, _observed, acted = self.later_observer(expire)
                    self.assertEqual(self.sweep(observe)[0], [])
                    self.assertTrue(acted)
                    # Ordinary singleton recovery keeps its established lease.
                    self.assertEqual([self.read(d)["state"] for d in ids],
                                     ["claimed"] if size == 1 else ["pending"] * size)
                    self.assert_original()

    def test_late_immutable_replacement_is_not_emitted_or_released(self):
        ids = self.seed_batch(3)
        changed = []
        def replace():
            path = PD.record_path(self.root, self.SID, ids[0])
            value = json.loads(path.read_text())
            value["row_revisions"] = {self.metas[0]["attempt_id"]: "replacement-revision"}
            path.write_text(json.dumps(value))
            changed.append(path.read_bytes())
        observe, _observed, acted = self.later_observer(replace)
        self.assertEqual(self.sweep(observe)[0], [])
        self.assertTrue(acted)
        self.assertEqual(PD.record_path(self.root, self.SID, ids[0]).read_bytes(), changed[0])
        self.assertEqual([self.read(d)["state"] for d in ids[1:]], ["pending", "pending"])

    def test_native_settlement_during_later_observation_holds_partial_group(self):
        ids = self.seed_batch(3)
        def settle():
            PD.ack_received(self.root, self.SID, ids[0], expected_identity=self.identities[0],
                            acked_by="fixture-other-native-receipt")
        observe, _observed, acted = self.later_observer(settle)
        self.assertEqual(self.sweep(observe)[0], [])
        self.assertTrue(acted)
        self.assertEqual([self.read(d)["state"] for d in ids], ["acked", "pending", "pending"])
        with self.retry_ready():
            remaining, _ = self.sweep()
        self.assertEqual([r["delivery_id"] for r in remaining], ids[1:])
        self.assert_original()

    def test_native_observation_budget_releases_whole_group_for_next_sweep(self):
        ids = self.seed_batch(3)
        clock = [0]
        observe, _observed, acted = self.later_observer(lambda: clock.__setitem__(0, 7_000_000_000))
        with mock.patch.object(SWEEP, "time", SimpleNamespace(monotonic_ns=lambda: clock[0], time_ns=time.time_ns)):
            records, _ = self.sweep(observe)
        self.assertTrue(acted)
        self.assertEqual(records, [])
        self.assertEqual([self.read(d)["state"] for d in ids], ["pending"] * 3)
        with self.retry_ready():
            recovered, _ = self.sweep()
        self.assertEqual([r["delivery_id"] for r in recovered], ids)
        self.assert_original()

    def test_submitted_earlier_member_is_held_without_requeue(self):
        for submitted in ("sent-ambiguous", "prepared", "accepted"):
            with self.subTest(submitted=submitted):
                ids = self.seed_batch(3)
                saved = []
                def submit():
                    current = self.read(ids[0])
                    if submitted == "sent-ambiguous":
                        PD.mark_sent_ambiguous(self.root, self.SID, ids[0], claim_owner=current["claim_owner"])
                    else:
                        identity = PD.submission_fence_identity(current, self.SID)
                        PD.prepare_submission_fence(self.root, self.SID, ids[0],
                                                    claim_owner=current["claim_owner"], expected_identity=identity)
                        if submitted == "accepted":
                            PD.record_submission_accepted(self.root, self.SID, ids[0],
                                                          claim_owner=current["claim_owner"],
                                                          expected_identity=identity,
                                                          queue_submission_id="fixture-queue")
                    saved.append(PD.record_path(self.root, self.SID, ids[0]).read_bytes())
                observe, _observed, acted = self.later_observer(submit)
                self.assertEqual(self.sweep(observe)[0], [])
                self.assertTrue(acted)
                self.assertEqual(PD.record_path(self.root, self.SID, ids[0]).read_bytes(), saved[0])
                self.assertEqual([self.read(d)["state"] for d in ids[1:]], ["pending", "pending"])
                self.assertEqual(self.sweep()[0], [])
                self.assert_original()


class StrictGateReceiptRenderTest(unittest.TestCase):
    """The strict gate receipt a Codex owner raises is shown as a gate, with what to read."""

    def test_a_strict_gate_receipt_is_a_gate_notice_with_its_artifact(self):
        import dispatch_session_sweep as sweep
        record = {"delivery_id": "delivery-x", "receipt": {
            "kind": "human-gate", "route_id": "rt-0123456789abcdef", "route_file": "/r/route.json",
            "owner_attempt_id": "att-owner", "gate": "full-run-authorization",
            "artifact_path": "/art/gate.md"}}
        self.assertTrue(sweep.is_human_gate_record(record))
        text = sweep.delivery_context([(Path("/state"), [record])])
        self.assertTrue(text.startswith(sweep.GATE_DELIVERY_HEADER))
        self.assertIn("gate=full-run-authorization artifact=/art/gate.md", text)
        self.assertIn("route_file=/r/route.json", text)


class GateHeaderQuestionBoardTest(unittest.TestCase):
    """A gate's question is already on the Hearting question board: the delivery text never sends the
    agent to another question tool, and the header the previous release shipped is still recognized."""

    def test_the_gate_header_points_to_the_board_and_names_no_native_question_tool(self):
        header = SWEEP.GATE_DELIVERY_HEADER
        self.assertIn("question board", header)
        self.assertIn("do not ask them again through another tool", header)
        for tool in ("AskUserQuestion", "request_user_input", "`question`"):
            self.assertNotIn(tool, header)
        self.assertIn("workflow-supervisor.py release", header)           # an answer given in conversation is still recorded

    def test_the_previous_release_header_is_still_recognized_and_rebuilt_for_recovery(self):
        import dispatch_recipient_receipt as receipt
        shipped = SWEEP._SHIPPED_V440_GATE_DELIVERY_HEADER
        self.assertIn("AskUserQuestion", shipped)                           # frozen text of the earlier release
        self.assertIn(shipped + "\n", receipt._delivery_heads())
        rebuilt = SWEEP._shipped_headers(SWEEP.GATE_DELIVERY_HEADER + "\nroute_file=/r/route.json")
        self.assertTrue(rebuilt.startswith(shipped))


class OpenCodeTurnCarrierTest(IsolatedRootMixin, unittest.TestCase):
    """The OpenCode plugin carrier: look, claim and render through the shared sweep, hand the text
    to the idle session's next turn, then ack (taken) or release (not taken)."""

    SID = "ses-oc-parent"
    _seed = SweepTest._seed

    def env(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs.log").touch()
        env = dict(os.environ)
        env.update(HARNESS_STATE_ROOT=str(self.root), AGENT_DISPATCH_JOBS=str(self.root / "jobs.log"),
                   AGENT_HOME=str(ROOT))
        for key in ("AGENT_SESSION_ROLE", "AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_DEPTH",
                    "OPENCODE_DISPATCH_SLUG", "FLEET_TITLE_REFRESH"):
            env.pop(key, None)
        return env

    def seed_turn(self, **overrides):
        return self._seed(self.SID, recipient_kind="opencode-turn", **overrides)

    def _compute_notice(self, run_id, host, code=0, session_id=None, name=None, summary=""):
        import session_notice
        text = ((f"{name}: " if name else "") + f"run {run_id} on {host} ended with exit {code}"
                f"{summary}; read it with: compute-hosts tail {run_id}")
        row = session_notice.notify(
            "opencode", session_id or self.SID, key=f"compute-run:{run_id}", subject="compute run",
            text=text, required_action="report-to-user", jobs=self.root / "jobs.log")
        return {**row, SWEEP.STORAGE_KEY: session_id or self.SID}

    def test_compute_run_notices_bundle_deterministically_and_preserve_each_marker(self):
        records = [self._compute_notice(
            f"gpu-a-20261024-12000{i}-resnet-e4-w4", "gpu-a") for i in (1, 2, 3)]
        records += [self._compute_notice(
            f"gpu-a-20261024-12000{i}-resnet-e4-w5", "gpu-a") for i in (4, 5)]
        records.append(self._compute_notice("gpu-a-20261024-120006-resnet-e4-w4", "gpu-a", 2))
        forward = SWEEP.delivery_context([(self.root, records)])
        reverse = SWEEP.delivery_context([(self.root, list(reversed(records)))])
        self.assertEqual(forward, reverse)
        # The failure is shown first and on its own; the five normal ends are one routine line.
        self.assertRegex(forward.splitlines()[0], "^Hearting notices — [0-9]+, 1 to look at: Run failed: ")
        lines = SWEEP.notice_text.under_first_line(forward).splitlines()
        self.assertEqual(lines[1], "Needs attention (1), shown first:")
        self.assertIn("ended with exit 2", lines[2])
        self.assertIn("- Routine, nothing to do (5 runs): 5 ended normally -- "
                      "gpu-a-20261024-120001-resnet-e4-w4, gpu-a-20261024-120002-resnet-e4-w4, "
                      "gpu-a-20261024-120003-resnet-e4-w4 and 2 more", forward)
        self.assertEqual(forward.count("HEARTING_RECEIPT_V1 "), len(records))
        self.assertEqual(forward.count("run gpu-a-20261024-120004-resnet-e4-w5"), 0)
        self.assertTrue(all(record["delivery_id"] in forward for record in records))

    def test_named_compute_run_notices_bundle_by_name_and_the_summary_keeps_the_name(self):
        # `compute-hosts` leads an ended notice with the experiment catalog name; the sweep recognizes that
        # optional prefix, folds three exit-0 notices of one name and label, and says the name in the summary.
        named = [self._compute_notice(f"gpu-a-20261024-12000{i}-sweep", "gpu-a", name="잔향 줄임") for i in (1, 2, 3)]
        other = [self._compute_notice(f"gpu-a-20261024-12001{i}-sweep", "gpu-a", name="잡음 줄임") for i in (1, 2)]
        plain = [self._compute_notice(f"gpu-a-20261024-12002{i}-sweep", "gpu-a") for i in (1, 2, 3)]
        records = named + other + plain
        forward = SWEEP.delivery_context([(self.root, records)])
        reverse = SWEEP.delivery_context([(self.root, list(reversed(records)))])
        self.assertEqual(forward, reverse)
        # One routine line counts every run and names the catalog names first.
        self.assertIn("- Routine, nothing to do (8 runs): 8 ended normally -- "
                      "잔향 줄임, 잡음 줄임, gpu-a-20261024-120021-sweep and 2 more", forward)
        self.assertNotIn("Needs attention", forward)
        self.assertEqual(forward.count("run gpu-a-20261024-120011-sweep"), 0)
        self.assertEqual(forward.count("HEARTING_RECEIPT_V1 "), len(records))

    def test_a_named_run_that_carries_metrics_is_named_by_its_catalog_name_not_its_run_id(self):
        # The observation summary `compute-hosts` appends after a run's metrics must not hide the name.
        summary = ("; 마지막 val_loss=0.31 (step 900); 최고 val_loss=0.30 (step 800); 추세 개선"
                   "; 실제 2h05m / 계획 3h00m; run 기록 /a/b/c.json")
        records = [self._compute_notice(f"gpu-a-20261024-12000{i}-fit", "gpu-a", name="잔향 줄임", summary=summary)
                   for i in (1, 2)]
        self.assertEqual({SWEEP._notice_run(record) for record in records},
                         {("gpu-a-20261024-120001-fit", "잔향 줄임"), ("gpu-a-20261024-120002-fit", "잔향 줄임")})
        unnamed = self._compute_notice("gpu-a-20261024-120003-fit", "gpu-a", summary=summary)
        self.assertEqual(SWEEP._notice_run(unnamed), ("gpu-a-20261024-120003-fit",) * 2)

    def test_the_notice_pattern_takes_an_optional_name_and_nothing_else_in_front(self):
        tail = "run gpu-a-20261024-120001-x on gpu-a ended with exit 0; read it with: compute-hosts tail gpu-a-20261024-120001-x"
        for text, name in ((tail, None), ("잔향 줄임: " + tail, "잔향 줄임"), ("A — B: " + tail, "A — B")):
            match = SWEEP._COMPUTE_RUN_NOTICE_RE.fullmatch(text)
            self.assertIsNotNone(match, text)
            self.assertEqual(match.group("name"), name)
        self.assertIsNone(SWEEP._COMPUTE_RUN_NOTICE_RE.fullmatch("line one\n잔향: " + tail))   # one line only
        self.assertIsNone(SWEEP._COMPUTE_RUN_NOTICE_RE.fullmatch("잔향 줄임 " + tail))          # the name needs its colon

    def test_a_compute_run_notice_with_fields_is_judged_by_them_and_an_older_one_by_its_words(self):
        import session_notice

        def notice(run_id, text, **fields):
            row = session_notice.notify("opencode", self.SID, key=f"compute-run:{run_id}", subject="compute run",
                                        text=text, required_action="report-to-user", jobs=self.root / "jobs.log",
                                        **fields)
            return {**row, SWEEP.STORAGE_KEY: self.SID}

        def ended(run_id, code, name=None):
            return ((f"{name}: " if name else "")
                    + f"run {run_id} on gpu-a ended with exit {code}; read it with: compute-hosts tail {run_id}")
        runs = [f"gpu-a-20261024-12000{i}-fit" for i in range(1, 7)]
        # Reworded ends (as a later catalog wording may put them) are judged by their fields.
        reworded = [notice(run_id, f"{run_id} finished normally", exit_code=0, host="gpu-a") for run_id in runs[:2]]
        for record, run_id in zip(reworded, runs):
            run = SWEEP._compute_run_notice(record)
            self.assertEqual((run["run_id"], run["host"], run["exit"], run["label"], run["name"]),
                             (run_id, "gpu-a", 0, "fit", ""))
        # The same words without the fields are an older notice: read from its words, not recognized.
        self.assertIsNone(SWEEP._compute_run_notice(notice(runs[2], f"{runs[2]} finished normally")))
        older = SWEEP._compute_run_notice(notice(runs[3], ended(runs[3], 4, name="잔향 줄임")))
        self.assertEqual((older["exit"], older["host"], older["name"]), (4, "gpu-a", "잔향 줄임"))
        # A field that disagrees with the words wins: the words say exit 0, the run ended with 2.
        failed = notice(runs[4], ended(runs[4], 0, name="잔향 줄임"), exit_code=2, host="gpu-a")
        self.assertEqual((SWEEP._compute_run_notice(failed)["exit"], SWEEP._notice_run(failed)),
                         (2, (runs[4], "잔향 줄임")))
        # A host field that is not the run's own host makes it no canonical notice, whatever the words say.
        self.assertIsNone(SWEEP._compute_run_notice(notice(runs[5], ended(runs[5], 0), exit_code=0, host="gpu-b")))
        lines = SWEEP.delivery_context([(self.root, reworded + [failed])], first_line=False).splitlines()
        self.assertEqual(lines[1], "Needs attention (1), shown first:")
        self.assertIn(runs[4], lines[2])
        self.assertIn(f"- Routine, nothing to do (2 runs): 2 ended normally -- {runs[0]}, {runs[1]}",
                      "\n".join(lines))

    def test_idle_opencode_finds_and_acks_notice_under_lineage_predecessor(self):
        predecessor = "ses-oc-before-clear"
        record = self._compute_notice("gpu-a-20261024-130000-resnet-e4", "gpu-a",
                                      session_id=predecessor)
        sessions = Path(os.environ["XDG_STATE_HOME"]) / "hearting" / "session-tidy" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / "pane-ledger.jsonl").write_text(json.dumps({
            "event": "succession", "source": "tidy-clear", "harness": "opencode",
            "from": predecessor, "sid": self.SID,
        }) + "\n", encoding="utf-8")
        import dispatch_seat_handover as handover
        seat = SimpleNamespace(kind="pane", key="fixture-pane")
        with mock.patch.object(handover, "pane_seat", return_value=seat):
            addressed, _count = SWEEP.addressed_records(self.root, "opencode-turn", self.SID)
            self.assertEqual([item["delivery_id"] for item in addressed], [record["delivery_id"]])
            claimed, _count = SWEEP.sweep_deliver(self.root, "opencode-turn", self.SID)
            self.assertEqual([item["delivery_id"] for item in claimed], [record["delivery_id"]])
            self.assertEqual(SWEEP.ack_delivered(self.root, self.SID, claimed,
                                                 acked_by="fixture-opencode"), 1)
        stored = PD.read(self.root, predecessor, record["delivery_id"])
        self.assertEqual(stored["state"], "acked")

    def test_plugin_refreshes_changed_lineage_and_expires_negative_owed_cache(self):
        predecessor = "ses-oc-cache-origin"
        sessions = Path(os.environ["XDG_STATE_HOME"]) / "hearting" / "session-tidy" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        ledger = sessions / "pane-cache.jsonl"
        ledger.write_text(json.dumps({"event": "succession", "source": "tidy-clear",
                                      "harness": "opencode", "from": predecessor,
                                      "sid": self.SID}) + "\n", encoding="utf-8")
        body = r'''
const sid = "ses-oc-parent";
        const ledger = `${process.env.XDG_STATE_HOME}/hearting/session-tidy/sessions/pane-cache.jsonl`;
        const out = {env: {}};
        await hooks["shell.env"]({sessionID: sid}, out);
await hooks.event({event: {type: "session.idle", properties: {sessionID: sid}}});
await new Promise(r => setTimeout(r, 250));
writeFileSync(ledger, JSON.stringify({event: "succession", source: "tidy-clear",
  harness: "opencode", from: "ses-oc-cache-origin", sid: "ses-oc-next"}) + "\n");
await hooks.event({event: {type: "session.idle", properties: {sessionID: sid}}});
await new Promise(r => setTimeout(r, 250));
assert.equal(prompts.length, 0, "a cached predecessor digest survived a lineage generation change");
const created = childProcess.spawnSync("python3", ["-c", `import os,sys; from pathlib import Path; ` +
  `sys.path.insert(0, os.path.join(os.environ["AGENT_HOME"], "utilities")); ` +
  `import session_notice; session_notice.notify("opencode", "${sid}", ` +
  `key="cache-expiry", subject="cache", text="arrived", jobs=Path(os.environ["HARNESS_STATE_ROOT"])/"jobs.log")`],
  {encoding: "utf8"});
assert.equal(created.status, 0, created.stderr);
await new Promise(r => setTimeout(r, 1350));
await hooks.event({event: {type: "session.idle", properties: {sessionID: sid}}});
for (let i = 0; i < 100 && !prompts.length; i++) await new Promise(r => setTimeout(r, 50));
''';
        const_result = self.run_plugin(body)
        self.assertEqual(len(const_result["prompts"]), 1,
                         f"negative cache expiry did not reveal the new record: {const_result['logs']}")

    def test_internal_recipients_action_returns_lineage_digest_and_generation(self):
        output = io.StringIO()
        graph = SimpleNamespace(generation=("/isolated/sessions", (("a.jsonl", 1, 2, 3, 7, 9, 0o100600,
                                                                  "readable-bytes-digest"),), (1, 2, 3, 4, 5, 0o40700)))
        with mock.patch.object(SWEEP, "_state_roots", return_value=[self.root]), \
                mock.patch("dispatch_seat_handover.lineage_graph", return_value=graph), \
                mock.patch("dispatch_seat_handover.storage_recipients",
                           return_value=[(self.SID, None), ("ses-predecessor", frozenset())]), \
                mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(self.root)}), \
                contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main(["recipients", "--recipient-kind", "opencode-turn",
                                         "--session", self.SID]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["digests"], sorted(hashlib.sha256(s.encode()).hexdigest()
                                                    for s in (self.SID, "ses-predecessor")))
        self.assertTrue(result["generation"])
    def seed_cycle_batch(self, *, materialize_second=True, member_count=2):
        from datetime import datetime, timezone
        from route_identity import route_hash
        serial = getattr(self, "_batch_serial", 0) + 1
        self._batch_serial = serial
        jobs = self.root / "jobs.log"
        jobs.parent.mkdir(parents=True, exist_ok=True)
        jobs.touch(exist_ok=True)
        route_path = self.root / f"batch-route-{serial}.json"
        route = {"route_id": f"rt-opencode-batch-{serial}",
                 "parent_cycle_id": f"cycle-opencode-batch-{serial}",
                 "nodes": [{"id": "frame"}]}
        route["route_hash"] = route_hash(route)
        route_path.write_text(json.dumps(route), encoding="utf-8")
        self._last_batch_route = (serial, route_path, route, jobs)
        ids = [f"delivery-{serial:08x}{index:024x}" for index in range(member_count)]
        attempts = [f"att-opencode-{serial}-{index}" for index in range(member_count)]
        for index, (delivery_id, attempt_id) in enumerate(zip(ids, attempts)):
            receipt = _receipt(
                state="ready", parent_attempt_id="att-opencode-parent",
                job_registry=str(jobs), delivery_classification="success",
                children=[{"attempt_id": attempt_id, "status": "done", "readiness": "ready",
                           "required_action": "advance-completed", "delivery_classification": "success"}])
            if index == 0 or materialize_second:
                self.seed_turn(delivery_id=delivery_id, attempt_ids=[attempt_id],
                               parent_attempt_id="att-opencode-parent", route_id=route["route_id"],
                               route_node="frame", receipt=receipt,
                               row_revisions={attempt_id: f"revision-{index}"})
            metadata = {"attempt_id": attempt_id, "dispatch_depth": "1", "registered_worker": "1",
                        "worker_type": "frame", "parent_sid": self.SID, "delivery_intent": "1",
                        "delivery_id": delivery_id, "failure_class": "pass", "note": "completed-marker",
                        "delivery_intent_at_ns": str(time.monotonic_ns()),
                        "launch_outcome": "reaped-before-publish",
                        "route_file": str(route_path), "route_id": route["route_id"],
                        "route_hash": route["route_hash"], "route_node": "frame"}
            stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            with jobs.open("a", encoding="utf-8") as handle:
                handle.write(stamp + "\tdone\t/r\t/w\ttask\t" +
                             ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n")
        return ids

    def seed_cycle_failure(self):
        from datetime import datetime, timezone
        serial, route_path, route, jobs = self._last_batch_route
        delivery_id = f"delivery-{serial:08x}{99:024x}"
        attempt_id = f"att-opencode-{serial}-failure"
        receipt = _receipt(
            state="attention", parent_attempt_id="att-opencode-parent",
            job_registry=str(jobs), delivery_classification="attention",
            children=[{"attempt_id": attempt_id, "status": "done", "readiness": "ready",
                       "required_action": "inspect-done-failure",
                       "delivery_classification": "attention"}])
        self.seed_turn(delivery_id=delivery_id, attempt_ids=[attempt_id],
                       parent_attempt_id="att-opencode-parent", route_id=route["route_id"],
                       route_node="frame", receipt=receipt,
                       row_revisions={attempt_id: "failure-revision"})
        metadata = {"attempt_id": attempt_id, "dispatch_depth": "1", "registered_worker": "1",
                    "worker_type": "frame", "parent_sid": self.SID, "delivery_intent": "1",
                    "delivery_id": delivery_id, "failure_class": "fail", "note": "dead-worker-fail",
                    "delivery_intent_at_ns": str(time.monotonic_ns()),
                    "launch_outcome": "reaped-before-publish", "route_file": str(route_path),
                    "route_id": route["route_id"], "route_hash": route["route_hash"],
                    "route_node": "frame"}
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with jobs.open("a", encoding="utf-8") as handle:
            handle.write(stamp + "\tdone\t/r\t/w\ttask\t" +
                         ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n")
        return delivery_id

    def state(self):
        return PD.read(self.root, self.SID, "delivery-" + "a" * 32)["state"]

    def _mark_sent_ambiguous(self, delivery_id):
        owner = "prior-carrier-" + delivery_id[-1]
        PD.claim(self.root, self.SID, delivery_id, claim_owner=owner,
                 lease_seconds=30, require_generation_proof=False)
        return PD.mark_sent_ambiguous(
            self.root, self.SID, delivery_id, claim_owner=owner)

    def _expire_ambiguous(self, delivery_ids):
        for delivery_id in delivery_ids:
            record = PD.read(self.root, self.SID, delivery_id)
            PD.reclaim(self.root, self.SID, delivery_id,
                       now_ns=record["claim_deadline_ns"] + 1)

    def cli(self, action, stdin=""):
        proc = subprocess.run([sys.executable, str(HERE / "dispatch_session_sweep.py"), action,
                               "--recipient-kind", "opencode-turn", "--session", self.SID],
                              input=stdin, capture_output=True, text=True, env=self.env(), check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def settle_at(self, handed, now_ns, messages=None):
        output = io.StringIO()
        payload = {**handed, "messages": messages or []}
        with mock.patch.object(SWEEP, "_state_roots", return_value=[self.root]), \
                mock.patch.object(SWEEP.time, "monotonic_ns", return_value=now_ns), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main([
                "settle", "--recipient-kind", "opencode-turn", "--session", self.SID,
            ]), 0)
        return json.loads(output.getvalue())

    def test_expectations_without_markers_skip_discovery(self):
        # No marker named a batch: expectations must not re-run the claim
        # pass's discovery (measured 2026-12-13: that unbounded re-run ate
        # the action budget on every tick and starved OpenCode delivery).
        with mock.patch.object(SWEEP, "addressed_records",
                               side_effect=AssertionError("discovery ran without markers")):
            self.assertEqual(SWEEP._opencode_delivery_expectations(
                [self.root], "opencode-turn", self.SID, []), [])
            self.assertEqual(SWEEP._opencode_delivery_expectations(
                [self.root], "opencode-turn", self.SID,
                [{"role": "user", "parts": [{"type": "text", "text": "plain prompt"}]}]), [])

    def test_deliver_claim_pass_gets_a_fresh_budget_after_expectations(self):
        # The expectations rebuild may consume the whole action budget under
        # load; the claim pass must still claim in the same tick.
        self.seed_turn()
        clock = [time.monotonic_ns()]
        original = SWEEP._opencode_delivery_expectations

        def slow_expectations(*args, **kwargs):
            result = original(*args, **kwargs)
            clock[0] += int((SWEEP.ACTION_BUDGET_SECONDS + 30) * 1_000_000_000)
            return result

        output = io.StringIO()
        with mock.patch.object(SWEEP, "_state_roots", return_value=[self.root]), \
                mock.patch.object(SWEEP, "_opencode_delivery_expectations", slow_expectations), \
                mock.patch.object(SWEEP.time, "monotonic_ns", side_effect=lambda: clock[0]), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"messages": []}))), \
                contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main([
                "deliver", "--recipient-kind", "opencode-turn", "--session", self.SID,
            ]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual([item["delivery_id"] for item in result["records"]],
                         ["delivery-" + "a" * 32])
        self.assertEqual(self.state(), "claimed")

    def test_v2_plugin_delivers_one_turn_and_settles_without_resend(self):
        """The V2 translation layer carries one opencode-turn record through the native
        prompt shape, settles it from session.context, and does not send it again."""
        self.v2_turn_carrier_case()

    def test_v2_execution_and_form_events_preserve_waits_and_one_delivery(self):
        self.v2_turn_carrier_case(interleave_events=True)

    def test_v2_carrier_withholds_unknown_native_identity_idle_and_late_execution(self):
        for scenario in ("wrong-session", "child", "directory", "get-error", "history-error",
                         "wait-error", "missing-wait", "busy", "busy-at-second-wait"):
            with self.subTest(scenario=scenario):
                self.v2_turn_carrier_case(scenario)

    def test_v2_service_hosted_carrier_needs_no_tui_selection_of_its_own_process(self):
        # OpenCode 2.0.32 runs server plugins in `opencode serve --service`; the TUI's
        # selection record names the TUI pid, never the service. Measured 2026-11-10:
        # the old process-bound proof withheld every wake there.
        self.v2_turn_carrier_case(selection=False)

    def v2_turn_carrier_case(self, scenario="success", *, interleave_events=False, selection=True):
        self.seed_turn()
        plugin = ROOT / "adapters/opencode/plugins/hearting-guards.js"
        js = r'''
import assert from "node:assert/strict";
import { AsyncResource } from "node:async_hooks";
import { pathToFileURL } from "node:url";
const plugin = (await import(pathToFileURL(PLUGIN))).default;
const prompts = [], logs = [], contextRows = [];
// Drive the real carrier only after the subscriber consumed each event.
// The interleaving needs two passes, not a race with a 10 s wall clock.
let tick, next;
const interval = globalThis.setInterval;
globalThis.setInterval = (fn, ms, ...args) => {
  if (ms !== 5000) return interval(fn, ms, ...args);
  tick = AsyncResource.bind(fn);
  return {unref() {}};
};
const emit = (type, data) => new Promise(resolve => {
  assert(next, "event consumer is not listening");
  const push = next;
  next = null;
  push({event: {type, data}, resolve});
});
const sessionID = "ses-oc-parent";
const scenario = SCENARIO;
const interleaveEvents = INTERLEAVE_EVENTS;
let releaseExecution, observedWait;
const executionGate = new Promise(resolve => { releaseExecution = resolve });
const firstWait = new Promise(resolve => { observedWait = resolve });
let waits = 0;
const hooks = new Map();
const ctx = {
  location: { directory: process.cwd(), project: { id: "fixture" } },
  app: { log: async (entry) => { logs.push(entry.body); } },
  session: {
    get: async ({ sessionID: sid }) => {
      if (scenario === "get-error") throw new Error("native read unavailable");
      return { id: scenario === "wrong-session" ? "other" : sid,
        projectID: "fixture", agent: "build", title: "Main work",
        ...(scenario === "child" ? {parentID: "parent"} : {}),
        time: { created: 1, updated: 1 },
        location: { directory: scenario === "directory" ? process.env.HOME : process.cwd() } };
    },
    wait: async ({ sessionID: sid }, { signal }) => {
      assert.equal(sid, sessionID);
      waits++;
      if (interleaveEvents && waits === 1) { observedWait(); await executionGate; }
      if (scenario === "wait-error") throw new Error("native idle unavailable");
      if (scenario === "busy") await new Promise((_, reject) =>
        signal.addEventListener("abort", () => reject(new Error("native wait aborted")), {once: true}));
      // OpenCode 2 hosts plugins in its shared service, so no TUI selection is the
      // authority there; a native execution that starts before the send withholds it.
      if (scenario === "busy-at-second-wait" && waits === 2) throw new Error("native execution started");
    },
    prompt: async (request) => {
      if (!request || typeof request.text !== "string" || request.prompt) {
        throw new Error("PromptInput requires top-level text");
      }
      prompts.push(request);
      contextRows.push({ id: "msg_fixture", time: { created: Date.now() },
                         type: "user", text: request.text });
    },
    context: async () => {
      if (scenario === "history-error") throw new Error("native context unavailable");
      return contextRows;
    },
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    while (!signal.aborted) {
      const item = await new Promise(resolve => {
        next = resolve;
        signal.addEventListener("abort", () => resolve(null), {once: true});
      });
      if (!item) break;
      yield item.event;
      item.resolve();
    }
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
};
if (scenario === "missing-wait") delete ctx.session.wait;
const cleanup = await plugin.setup(ctx);
const carrierLog = (stage, reason) => logs.some((row) =>
  row?.service === "hearting-completion-carrier" && row.extra?.stage === stage
  && row.extra?.reason === reason);
try {
  await hooks.get("tool.execute.before")({ tool: "shell", sessionID, input: { command: "launch" } });
  const env = {};
  await hooks.get("shell.create.before")({ command: "launch", env });
  // A child (task) session's turn is its parent's: deliver() admits root sessions
  // only, so its launch is not told that this carrier will wake it.
  assert.equal(env.AGENT_PARENT_COMPLETION_CARRIER,
    scenario === "child" ? "" : "opencode-turn:" + sessionID);
  await emit("session.execution.succeeded", { sessionID });
  if (scenario !== "child") {
    const firstPass = tick();
    if (interleaveEvents) {
      await firstWait;
      await emit("session.execution.started", { sessionID });
      releaseExecution();
      await firstPass;
      assert.ok(carrierLog("skip", "native-admission-withheld"), JSON.stringify(logs));
      assert.equal(prompts.length, 0, "execution start must stop the in-flight delivery");
      const sidecar = `${process.env.XDG_STATE_HOME}/agent-fleet/interactions/opencode/${sessionID}.json`;
      for (const close of ["form.replied", "form.cancelled"]) {
        // Clear the prior execution or reply status without ticking. Only the
        // new form can then withhold the pending delivery on this pass.
        await emit("session.execution.succeeded", { sessionID });
        const id = "form-" + close;
        await emit("form.created", { form: { sessionID, id,
          questions: [{ question: "PRIVATE-PROMPT", options: ["PRIVATE-CHOICE"] }] } });
        for (let i = 0; i < 200 && !carrierFs.existsSync(sidecar); i++) {
          await new Promise(resolve => setTimeout(resolve, 50));
        }
        const observation = JSON.parse(carrierFs.readFileSync(sidecar, "utf8"));
        assert.equal(observation.session_id, sessionID);
        assert.equal(observation.request_id, id);
        assert.equal(observation.source, "opencode-form");
        assert.doesNotMatch(JSON.stringify(observation), /PRIVATE-|questions|options/);
        await tick();
        assert.equal(prompts.length, 0, "an open form cannot admit the retained delivery");
        await emit(close, { sessionID, id, answers: ["PRIVATE-ANSWER"] });
        for (let i = 0; i < 200 && carrierFs.existsSync(sidecar); i++) {
          await new Promise(resolve => setTimeout(resolve, 50));
        }
        assert.equal(carrierFs.existsSync(sidecar), false, "the exact form must close its wait");
      }
      await emit("session.execution.failed", { sessionID });
      await tick();
    } else {
      await firstPass;
    }
  }
  if (scenario === "child") {
    if (tick) await tick();
    assert.equal(prompts.length, 0, "a child session is never prompted");
  } else if (scenario !== "success") {
    const reason = scenario === "history-error" ? "native-history-unavailable"
      : scenario === "busy-at-second-wait" ? "final-admission-withheld-released"
      : "native-admission-withheld";
    assert.ok(carrierLog("skip", reason), JSON.stringify(logs));
    assert.equal(prompts.length, 0, "unknown native evidence or another selection cannot admit a prompt");
    if (scenario === "busy-at-second-wait") assert.equal(waits, 2);
  } else {
    assert.ok(carrierLog("settle", "native-receipt"),
              "the V2 carrier did not settle from session.context evidence: " + JSON.stringify(logs));
    assert.equal(prompts.length, 1, "one record must produce exactly one prompt");
    assert.equal(prompts[0].sessionID, sessionID);
    assert.equal(prompts[0].delivery, "steer");
    assert.equal(typeof prompts[0].text, "string");
    assert.ok(prompts[0].text.includes("att-0000000000000000000000000000bbbb"));
    await emit("session.execution.succeeded", { sessionID });
    await tick();
    assert.equal(prompts.length, 1, "a settled turn was delivered again on the next idle");
  }
  console.log(JSON.stringify({ prompts, logs }));
} finally { await cleanup(); }
'''.replace("PLUGIN", json.dumps(str(plugin))).replace("SCENARIO", json.dumps(scenario)).replace(
            "INTERLEAVE_EVENTS", json.dumps(interleave_events))
        env = self.env()
        js = self.admitted_plugin_script(js, selection=selection)
        run = subprocess.run([self.native_node(), "--input-type=module", "-e", js], env=env, cwd=str(self.root),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        self.assertEqual(self.state(), "acked" if scenario == "success" else "pending")
        result = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(len(result["prompts"]), int(scenario == "success"))
        if scenario == "success":
            self.assertNotIn("prompt", result["prompts"][0])

    def test_v2_service_rearm_leaves_completion_records_to_natural_arming(self):
        # A completion record alone carries only a recipient digest (no sid to
        # enumerate), so it is not a rearm candidate: only a courier peer row
        # naming the recipient sid is (see the completion-courier cases below).
        # A resting session with only a bare completion record is reached by
        # natural arming (created/idle/tool) alone.
        self.v2_service_rearm_case("root")

    def test_v2_service_rearm_leaves_mixed_completion_records_to_natural_arming(self):
        self.v2_service_rearm_case("mixed")

    def test_v2_service_rearm_leaves_crowded_completion_records_to_natural_arming(self):
        # Kept from the R1 shape (120 settled records ahead of the owed one): the owed
        # completion stays pending here because no courier row names its recipient,
        # not because a settled record hid it.
        self.v2_service_rearm_case("crowded")

    def test_v2_service_rearm_wakes_a_resting_root_for_an_owed_completion(self):
        # The courier's peer row for a registered completion names the recipient
        # sid (to.session_id), so a resting root owed only that completion must
        # rearm by the timer look alone and receive it exactly once.
        self.v2_service_rearm_case("completion-courier")

    def test_v2_service_rearm_wakes_once_when_two_courier_rows_name_one_completion(self):
        # Two courier rows for the same completion must not prompt twice: the
        # armed carrier claims the record once and acks it.
        self.v2_service_rearm_case("completion-courier-duplicate")

    def test_v2_service_rearm_sends_nothing_for_an_acked_completion(self):
        # A courier row whose completion record is already acked names no owed
        # work: no arming prompt, and the record stays acked.
        self.v2_service_rearm_case("completion-courier-acked")

    def test_v2_service_rearm_bundles_two_owed_completions_into_one_wake(self):
        # Two completions owed to one resting session arrive as one prompt.
        self.v2_service_rearm_case("completion-courier-two")

    def test_v2_service_rearm_still_leaves_a_session_notice_row_to_natural_arming(self):
        # Only the registered-completion producer schema names a rearm
        # candidate; a session-notice producer row stays out of the look even
        # though it names the same sid, so the owed completion stays pending.
        self.v2_service_rearm_case("completion-notice-row")

    def test_v2_service_rearm_leaves_everything_as_it_was_when_enumeration_is_unavailable(self):
        # No service registration: this process is not the shared service, so the
        # ownership gate keeps enumeration (and arming) off entirely.
        self.v2_service_rearm_case("unavailable")

    def test_v2_service_rearm_does_not_run_in_a_foreign_pid_process(self):
        # Registration names a different pid (standalone/headless server): no arming.
        self.v2_service_rearm_case("foreign-pid")

    def test_v2_service_rearm_delivers_a_pending_peer_row_to_a_resting_root_by_timer_alone(self):
        # The peer 글 version of the resting-session gap: the shell inject is off for OpenCode, so
        # its row waits for the plugin callback - which a session that only rests (no event, no
        # tool run since setup) must still reach through the rearm look and the timer pass.
        self.v2_service_rearm_case("peer")

    def test_v2_service_rearm_reads_a_row_again_after_a_transient_read_failure(self):
        # Review r2 🔴: a row that could not be read on one pass must not be left out of a cached
        # candidate list keyed by the unchanged directory mtime. The first instance's setup pass
        # meets one transient read failure on the parent's row; a second instance (a plugin
        # reload, same module) must read that row again and arm the parent.
        self.v2_service_rearm_case("flaky-read")

    def test_v2_service_rearm_does_not_arm_a_lineage_successor(self):
        # R2 scope: a lineage row's successor B is not a rearm candidate (the row names
        # only A; B is confirmed by the helper on an armed pass, never guessed here).
        # B is reached by its own natural arming only. The row stays pending.
        self.v2_service_rearm_case("lineage")

    def test_v2_service_rearm_does_not_arm_a_lineage_successor_when_the_origin_is_archived(self):
        self.v2_service_rearm_case("lineage-archived")

    def test_v2_service_rearm_never_arms_a_session_from_another_directory(self):
        # The foreign session IS enumerated (its peer row names it), but the per-session
        # native get proof (directory realpath vs this location) rejects it, so 15
        # location instances cannot arm (and double-send) the same resting session.
        self.v2_service_rearm_case("other-directory")

    def _cancel_peer_duty_for_exit(self, ref, sid, *, direct=False):
        # Close the exact message duty the way the steward runner does when the
        # recipient session has ended: the pending row itself stays pending.
        # direct=True bypasses cancel_message_obligation's live-claim guard via the
        # store mediation it wraps, synthesizing a duty closed while a claim is held.
        import peer_steward_native as native
        from fleet.collectors import steward

        message = PM._read_pending(ref)
        store = peer_obligations.ObligationStore()
        identity = {"server": "default", "pane": "", "harness": "opencode", "session_id": sid}
        duty = store.create("message-" + ref, "message", identity,
            {"ref": ref, "body_digest": message["body_sha256"],
             "from": message["from"], "to": message["to"]})
        evidence = {"kind": "recipient-session-ended", "server": "default",
                    "harness": "opencode", "session_id": sid, "lifetime": "ended",
                    "recipient_binding": PM.pending_delivery_binding(message, include_acked=True)}
        with mock.patch.object(native, "native_lifetime", return_value="ended"), \
             mock.patch.object(steward, "session_liveness", return_value="ended"):
            if direct:
                closed = store.cancel_message_delivery(
                    duty["id"], expected_revision=duty["revision"], ref=ref,
                    body_digest=message["body_sha256"], identity=identity,
                    message=message, evidence=evidence)
                self.assertIsNotNone(closed)
                self.assertEqual(closed.get("state"), "cancelled")
            else:
                self.assertEqual(PM.cancel_message_obligation(
                    ref, duty_id=duty["id"], expected_revision=duty["revision"],
                    identity=identity, message=message, evidence=evidence), "cancelled")
        self.assertTrue(store.message_delivery_terminal(PM._read_pending(ref)))
        return duty

    def test_terminal_pending_rows_never_reserve_or_begin_write(self):
        # A row whose message duty already ended (recipient exit) must never open a
        # new send: reserve refuses, the listing skips it - trailer or no-trailer -
        # while a live row to the same session still reserves and begins.
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        for kwargs in ({}, {"with_trailer": False}):
            _text, ref = PM.prepare_peer_message("terminal body", sender, recipient,
                                                 defer=True, **kwargs)
            self._cancel_peer_duty_for_exit(ref, self.SID)
            self.assertIsNone(
                PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight"), kwargs)
            self.assertNotIn(ref, [row["ref"] for row in PM.pending_messages(recipient)], kwargs)
        _text, live_ref = PM.prepare_peer_message("live body", sender, recipient, defer=True)
        reserved = PM.reserve_pending_herdr(live_ref, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        begun = PM.begin_pending_write(reserved, recipient=recipient,
                                       receipt="opencode-prompt-inflight")
        self.assertIsNotNone(begun)
        self.assertEqual(begun["state"], "unverified")

    def test_cancel_after_reserve_blocks_begin_write(self):
        # The duty closes between reserve and begin-write: the write must refuse.
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        _text, ref = PM.prepare_peer_message("race body", sender, recipient, defer=True)
        reserved = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        self._cancel_peer_duty_for_exit(ref, self.SID, direct=True)
        self.assertIsNone(PM.begin_pending_write(
            reserved, recipient=recipient, receipt="opencode-prompt-inflight"))

    def test_terminal_rows_do_not_consume_the_top_five_window(self):
        # Six closed pending rows ahead of a live one: the delivery window (first
        # five listed) must still reach the live row.
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        for number in range(6):
            _text, ref = PM.prepare_peer_message(f"closed {number}", sender, recipient, defer=True)
            self._cancel_peer_duty_for_exit(ref, self.SID)
        _text, live_ref = PM.prepare_peer_message("live last", sender, recipient, defer=True)
        listed = [row["ref"] for row in PM.pending_messages(recipient)]
        self.assertEqual(listed[:5], [live_ref])

    def test_unreadable_duty_holds_opencode_delivery_until_it_reads_again(self):
        # Duty read failures (EIO, malformed record, invalid record) hold the row:
        # not listed, not reserved. A missing duty is not an error - once reads
        # work again the live row reserves and begins, and the cancelled row
        # stays blocked.
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        _text, closed_ref = PM.prepare_peer_message("closed body", sender, recipient, defer=True)
        self._cancel_peer_duty_for_exit(closed_ref, self.SID)
        _text, live_ref = PM.prepare_peer_message("live body", sender, recipient, defer=True)
        failures = [OSError("EIO"), ValueError("bad record"),
                    peer_obligations.ObligationError("peer-obligation-record-invalid")]
        for failure in failures:
            with mock.patch.object(peer_obligations.ObligationStore, "get", side_effect=failure):
                self.assertEqual(PM.pending_messages(recipient), [], failure)
                self.assertIsNone(PM.reserve_pending_herdr(
                    closed_ref, recipient, receipt="opencode-prompt-inflight"), failure)
                self.assertIsNone(PM.reserve_pending_herdr(
                    live_ref, recipient, receipt="opencode-prompt-inflight"), failure)
        reserved = PM.reserve_pending_herdr(live_ref, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        begun = PM.begin_pending_write(reserved, recipient=recipient,
                                       receipt="opencode-prompt-inflight")
        self.assertIsNotNone(begun)
        self.assertIsNone(PM.reserve_pending_herdr(
            closed_ref, recipient, receipt="opencode-prompt-inflight"))
        self.assertEqual([row["ref"] for row in PM.pending_messages(recipient)], [live_ref])

    def test_unreadable_duty_holds_begin_write_until_it_reads_again(self):
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        _text, ref = PM.prepare_peer_message("live body", sender, recipient, defer=True)
        reserved = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        with mock.patch.object(peer_obligations.ObligationStore, "get",
                               side_effect=OSError("EIO")):
            self.assertIsNone(PM.begin_pending_write(
                reserved, recipient=recipient, receipt="opencode-prompt-inflight"))
        begun = PM.begin_pending_write(reserved, recipient=recipient,
                                       receipt="opencode-prompt-inflight")
        self.assertIsNotNone(begun)

    def test_first_input_claim_keeps_existing_begin_write_policy(self):
        # First-input claims are outside the new terminal gate: with the duty
        # closed after reservation, begin-write follows the pre-existing policy.
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        _text, ref = PM.prepare_peer_message("first input body", sender, recipient, defer=True)
        reserved = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        claimed = dict(reserved)
        claimed["rpc_claim"] = dict(reserved["rpc_claim"], first_input=True)
        PM._save_pending(dict(PM._read_pending(ref), rpc_claim=claimed["rpc_claim"]))
        self._cancel_peer_duty_for_exit(ref, self.SID, direct=True)
        begun = PM.begin_pending_write(claimed, recipient=recipient,
                                       receipt="opencode-prompt-inflight")
        self.assertIsNotNone(begun)

    def _sealed_request_row(self, sender, recipient, body, *, confirm=True):
        # A real sealed formal request row: open_request + prepare with the
        # request seal/refs + confirm, exactly the handed-request send flow.
        import peer_request as pr
        record, reserved = pr.open_request(sender, recipient, title="합성 요청")
        rid = record["id"]
        seal = pr.request_seal(rid, 1, "request")
        line = pr.render_line(record, "request", revision=1, label="", body_lines=1)
        refs = [pr.ref_for(rid, 1, "request")]
        _text, ref = PM.prepare_peer_message(
            body + "\n" + line, sender, recipient, defer=True, refs=refs,
            request={"seal": seal, "line": line, "retry": None, "ref": reserved["ref"]})
        if confirm:
            pr.confirm(rid, ref, ref)
        return rid, ref

    def test_unreadable_request_record_holds_opencode_row_until_it_reads_again(self):
        # A sealed formal request whose record cannot be read back (missing
        # or corrupt) is held at listing/reserve/begin-write, never cancelled;
        # once the record reads again the same row reserves and begins.
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        rid, ref = self._sealed_request_row(sender, recipient, "unreadable body")
        path = pr._record_path(rid)
        saved = path.read_bytes()
        path.unlink()
        self.assertNotIn(ref, [row["ref"] for row in PM.pending_messages(recipient)])
        self.assertIsNone(PM.reserve_pending_herdr(
            ref, recipient, receipt="opencode-prompt-inflight"))
        path.write_bytes(saved)
        os.chmod(path, 0o600)
        self.assertIn(ref, [row["ref"] for row in PM.pending_messages(recipient)])
        reserved = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        begun = PM.begin_pending_write(reserved, recipient=recipient,
                                       receipt="opencode-prompt-inflight")
        self.assertIsNotNone(begun)
        self.assertEqual(begun["state"], "unverified")
        # Corrupt record: same hold on a fresh sealed row.
        rid2, ref2 = self._sealed_request_row(sender, recipient, "corrupt body")
        path2 = pr._record_path(rid2)
        saved2 = path2.read_bytes()
        path2.write_text("{not json", encoding="utf-8")
        os.chmod(path2, 0o600)
        self.assertNotIn(ref2, [row["ref"] for row in PM.pending_messages(recipient)])
        self.assertIsNone(PM.reserve_pending_herdr(
            ref2, recipient, receipt="opencode-prompt-inflight"))
        path2.write_bytes(saved2)
        os.chmod(path2, 0o600)
        self.assertIsNotNone(PM.reserve_pending_herdr(
            ref2, recipient, receipt="opencode-prompt-inflight"))

    def test_newer_sealed_revision_holds_an_older_send_before_confirm(self):
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012"}
        self.root.mkdir(parents=True, exist_ok=True)
        rid, old = self._sealed_request_row(sender, recipient, "first")
        _, entry = pr.reserve_message(rid, label="replacement")
        # Reserving a number alone has not displaced the opening.
        self.assertIn(old, [row["ref"] for row in PM.pending_messages(recipient)])
        claim = PM.reserve_pending_herdr(old, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(claim)
        _, new = PM.prepare_peer_message(
            "replacement body", sender, recipient, defer=True, refs=[pr.ref_for(rid, 2, "request")],
            request={"seal": pr.request_seal(rid, 2, "request"), "line": "replacement", "ref": entry["ref"]})
        self.assertEqual(pr._latest_revision(pr.load(rid))[0], 2)
        # The sender may stop between sealing and confirming the new revision.
        # Suppress the old write without letting the runner cancel it on uncertainty.
        self.assertFalse(PM._request_withdrawn(PM._read_pending(old)))
        begun = PM.begin_pending_write(claim, recipient=recipient, receipt="opencode-prompt-inflight")
        self.assertIsNone(begun)
        self.assertTrue(PM.release_pending_herdr_claim(claim))
        self.assertEqual([row["ref"] for row in PM.pending_messages(recipient)], [new])
        self.assertIsNone(PM.reserve_pending_herdr(old, recipient, receipt="opencode-prompt-inflight"))
        transfer = pr.requests_dir().parent / "transfers" / (new + ".json")
        saved = transfer.read_bytes()
        transfer.write_bytes(b"{")
        self.assertIsNone(PM.reserve_pending_herdr(old, recipient, receipt="opencode-prompt-inflight"))
        transfer.write_bytes(saved)
        self.assertIsNotNone(PM.reserve_pending_herdr(new, recipient, receipt="opencode-prompt-inflight"))
        pr.confirm(rid, new, new)
        self.assertTrue(PM._request_withdrawn(PM._read_pending(old)))

    def test_deeply_nested_request_holds_only_its_own_row(self):
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012"}
        self.root.mkdir(parents=True, exist_ok=True)
        rid, damaged = self._sealed_request_row(sender, recipient, "damaged")
        _, healthy = self._sealed_request_row(sender, recipient, "healthy")
        path = pr._record_path(rid)
        saved = path.read_bytes()
        nested = b"[" * 10000 + b"]" * 10000
        path.write_bytes(nested)
        self.assertEqual([row["ref"] for row in PM.pending_messages(recipient)], [healthy])
        self.assertIsNone(PM.reserve_pending_herdr(damaged, recipient, receipt="opencode-prompt-inflight"))
        path.write_bytes(saved)
        claim = PM.reserve_pending_herdr(damaged, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(claim)
        path.write_bytes(nested)
        self.assertIsNone(PM.begin_pending_write(claim, recipient=recipient, receipt="opencode-prompt-inflight"))
        self.assertEqual(PM._read_pending(damaged)["state"], "pending")
        path.write_bytes(saved)
        self.assertIsNotNone(PM.begin_pending_write(claim, recipient=recipient, receipt="opencode-prompt-inflight"))

    def test_cancelled_request_record_never_lists_or_reserves(self):
        # A readable cancelled record is confirmed-withdrawn: excluded from
        # the listing entirely, and reserve refuses through withdrawn().
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        rid, ref = self._sealed_request_row(sender, recipient, "cancelled body")
        record = pr.load(rid)
        record["state"] = "cancelled"
        pr._store(record)
        self.assertNotIn(ref, [row["ref"] for row in PM.pending_messages(recipient)])
        self.assertIsNone(PM.reserve_pending_herdr(
            ref, recipient, receipt="opencode-prompt-inflight"))
        # Cancel landing after the reservation blocks begin-write.
        rid2, ref2 = self._sealed_request_row(sender, recipient, "race cancel body")
        reserved = PM.reserve_pending_herdr(ref2, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        record2 = pr.load(rid2)
        record2["state"] = "cancelled"
        pr._store(record2)
        self.assertIsNone(PM.begin_pending_write(
            reserved, recipient=recipient, receipt="opencode-prompt-inflight"))

    def test_unreadable_request_rows_do_not_consume_the_top_five_window(self):
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        for number in range(5):
            rid, _ref = self._sealed_request_row(sender, recipient, f"held {number}")
            pr._record_path(rid).unlink()
        _rid, live_ref = self._sealed_request_row(sender, recipient, "live last")
        listed = [row["ref"] for row in PM.pending_messages(recipient)]
        self.assertEqual(listed[:5], [live_ref])

    def test_sending_state_sealed_row_still_flows(self):
        # Before confirm, the record is readable in its sending state: the
        # ordinary flow must not be held by the unreadable check.
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        _rid, ref = self._sealed_request_row(sender, recipient, "sending body", confirm=False)
        reserved = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        begun = PM.begin_pending_write(reserved, recipient=recipient,
                                       receipt="opencode-prompt-inflight")
        self.assertIsNotNone(begun)

    def test_plain_refs_only_row_keeps_legacy_flow(self):
        # A refs-only lineage row (no request seal) is outside the hold: a
        # missing request record changes nothing for it.
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        _text, ref = PM.prepare_peer_message("plain body", sender, recipient, defer=True)
        row = PM._read_pending(ref)
        row["refs"] = ["peer-request:rq-b20001:1:request"]
        PM._save_pending(row)
        self.assertIn(ref, [r["ref"] for r in PM.pending_messages(recipient)])
        self.assertIsNotNone(PM.reserve_pending_herdr(
            ref, recipient, receipt="opencode-prompt-inflight"))

    def test_unconfirmed_revision_holds_until_record_restored(self):
        # Readable record, but this row is not the revision's confirmed
        # original (revision absent, or its transfer_ref points elsewhere):
        # held at listing/reserve, and the restored record flows again.
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        for kind in ("revision-missing", "different-ref", "mode"):
            with self.subTest(kind=kind):
                rid, ref = self._sealed_request_row(sender, recipient, f"{kind} body")
                path = pr._record_path(rid)
                saved = path.read_bytes()
                if kind == "mode":
                    os.chmod(path, 0o644)
                else:
                    data = json.loads(saved)
                    if kind == "revision-missing":
                        data["revisions"] = []
                    else:
                        data["revisions"][0]["transfer_ref"] = "a" * 32
                    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    os.chmod(path, 0o600)
                self.assertNotIn(ref, [row["ref"] for row in PM.pending_messages(recipient)])
                self.assertIsNone(PM.reserve_pending_herdr(
                    ref, recipient, receipt="opencode-prompt-inflight"))
                path.write_bytes(saved)
                os.chmod(path, 0o600)
                self.assertIn(ref, [row["ref"] for row in PM.pending_messages(recipient)])
                reserved = PM.reserve_pending_herdr(
                    ref, recipient, receipt="opencode-prompt-inflight")
                self.assertIsNotNone(reserved)
                self.assertIsNotNone(PM.begin_pending_write(
                    reserved, recipient=recipient, receipt="opencode-prompt-inflight"))

    def test_followup_row_flows_and_membership_mismatch_holds(self):
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        rid, _first_ref = self._sealed_request_row(sender, recipient, "first body")
        _record, entry = pr.reserve_message(rid)
        seal = pr.request_seal(rid, entry["revision"], "followup")
        line = pr.render_line(pr.load(rid), "followup", revision=entry["revision"],
                              label="", body_lines=1)
        refs = [pr.ref_for(rid, entry["revision"], "followup")]
        _text, ref = PM.prepare_peer_message(
            "followup body\n" + line, sender, recipient, defer=True, refs=refs,
            request={"seal": seal, "line": line, "retry": None, "ref": entry["ref"]})
        # The follow-up has a seal but its revision already exists. It is
        # still an exact match while confirmation moves it out of sending.
        self.assertIn(ref, [row["ref"] for row in PM.pending_messages(recipient)])
        with mock.patch.object(pr, "load", wraps=pr.load) as reads:
            reserved = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
            reads.assert_called_once_with(rid)
        self.assertIsNotNone(reserved)
        pr.confirm(rid, ref, ref)
        with mock.patch.object(pr, "load", wraps=pr.load) as reads:
            begun = PM.begin_pending_write(reserved, recipient=recipient, receipt="opencode-prompt-inflight")
            reads.assert_called_once_with(rid)
        self.assertIsNotNone(begun)
        # Break the followups membership: same record, row no longer confirmed.
        rid2, ref2 = self._sealed_request_row(sender, recipient, "second first body")
        _record2, entry2 = pr.reserve_message(rid2)
        seal2 = pr.request_seal(rid2, entry2["revision"], "followup")
        line2 = pr.render_line(pr.load(rid2), "followup", revision=entry2["revision"],
                               label="", body_lines=1)
        refs2 = [pr.ref_for(rid2, entry2["revision"], "followup")]
        _text2, ref2 = PM.prepare_peer_message(
            "followup body two\n" + line2, sender, recipient, defer=True, refs=refs2,
            request={"seal": seal2, "line": line2, "retry": None, "ref": entry2["ref"]})
        pr.confirm(rid2, ref2, ref2)
        record2 = pr.load(rid2)
        for invalid in ([], "other-" + ref2, {ref2: True}):
            record2["revisions"][0]["followups"] = invalid
            pr._store(record2)
            self.assertNotIn(ref2, [r["ref"] for r in PM.pending_messages(recipient)])
            self.assertIsNone(PM.reserve_pending_herdr(
                ref2, recipient, receipt="opencode-prompt-inflight"))

    def test_report_and_cancel_seals_do_not_require_a_readable_request(self):
        # Seal each notice as its actual role. Rewriting the pending row's
        # role later would invalidate its link to the original transfer.
        import peer_request as pr
        recipient = {"harness": "opencode", "session_id": self.SID}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                  "name": "sender"}
        self.root.mkdir(parents=True, exist_ok=True)
        rid = "rq-b20001"
        self.assertIsNone(pr.load(rid))
        for n, role in enumerate(("report", "late-report", "cancel"), 1):
            with self.subTest(role=role):
                seal = pr.request_seal(rid, 1, role)
                _, ref = PM.prepare_peer_message(
                    f"notice body {role}", sender, recipient, defer=True, refs=[pr.ref_for(rid, 1, role)],
                    request={"seal": seal, "line": f"notice {role}", "ref": f"{n:032x}"})
                self.assertIn(ref, [r["ref"] for r in PM.pending_messages(recipient)])
                claim = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
                self.assertIsNotNone(claim)
                self.assertIsNotNone(PM.begin_pending_write(
                    claim, recipient=recipient, receipt="opencode-prompt-inflight"))

    def test_v2_service_rearm_never_prompts_a_session_whose_duty_ended(self):
        self.v2_service_rearm_case("peer-terminal")

    def _courier_peer_row(self, delivery_ids, body_extra="", extra_refs=()):
        # A courier peer row for already-seeded completion records, in the shape
        # the retained rewake writes: runtime sender, a
        # registered-runtime-completion-v1 producer binding naming the recipient,
        # the receipt marker as the body, and the exact dispatch_notice binding.
        import dispatch_recipient_receipt as receipt
        duty_id = "registered-batch-" + "1" * 32
        attempt_id = "att-0000000000000000000000000000bbbb"
        jobs = str(self.root / "jobs.log")
        bindings = []
        for did in delivery_ids:
            record = PD.read(self.root, self.SID, did)
            bindings.append(dict(
                duty_id=duty_id, jobs=jobs, attempt_id=attempt_id,
                carrier="opencode-turn", recipient_sid=self.SID,
                storage_recipient=self.SID, delivery_id=did,
                receipt_digest=record["receipt_digest"],
                claim_owner="retained-rewake:" + duty_id))
        first = bindings[0]
        producer = dict(
            schema="registered-runtime-completion-v1", duty_id=duty_id, jobs=jobs,
            attempt_id=attempt_id, carrier="opencode-turn",
            delivery_id=first["delivery_id"], receipt_digest=first["receipt_digest"],
            recipient={"harness": "opencode", "session_id": self.SID},
            route_id="rt-example", route_node="execute")
        if len(bindings) > 1:
            producer["dispatch_notices"] = [
                {key: binding[key] for key in (
                    "duty_id", "attempt_id", "delivery_id", "storage_recipient",
                    "receipt_digest", "claim_owner")}
                for binding in bindings]
        refs = [value for binding in bindings for value in (
            binding["duty_id"], binding["attempt_id"], binding["delivery_id"])]
        refs.extend(extra_refs)
        body = "\n".join(
            receipt.receipt_marker(PD.read(self.root, self.SID, did), self.SID)
            for did in delivery_ids) + body_extra
        _text, ref = PM.prepare_peer_message(
            body, {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
            {"harness": "opencode", "session_id": self.SID, "name": None},
            defer=True, refs=refs, producer_binding=producer)
        # A single notice binds as the singular dispatch_notice; a list is the
        # batch form and must hold more than one member to stay valid.
        PM.bind_dispatch_notice(ref, bindings[0] if len(bindings) == 1 else bindings)
        return ref

    def v2_service_rearm_case(self, scenario):
        owed = {"ses-oc-parent": "delivery-" + "a" * 32}
        peer_rows = {}
        if scenario == "peer":
            # No completion record is owed to anyone: only pending peer rows are. The parent's row
            # must arm it; child/worker/foreign rows (and rows for sessions the native read
            # cannot prove, which the look still has to pass over) must not. 120 further rows
            # put the parent beyond any most-recent-100 list window (review 🔴1): candidates
            # come from the pending store itself, so recency cannot hide it.
            sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                      "name": "sender"}
            targets = [self.SID, "ses-oc-child", "ses-oc-worker", "ses-oc-foreign", "ses-oc-hidden-child",
                       *("ses-oc-other-%d" % number for number in range(120))]
            self.root.mkdir(parents=True, exist_ok=True)
            for sid in targets:
                _text, ref = PM.prepare_peer_message("peer body for " + sid, sender,
                                                     {"harness": "opencode", "session_id": sid, "name": None},
                                                     defer=True)
                peer_rows[sid] = ref
            owed = {}
        if scenario == "peer-terminal":
            # A (parent) is live; B (ses-oc-term, same directory) ended and its
            # message duty was cancelled through the production path, yet its
            # original row is still pending. A must deliver; B must never prompt.
            sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                      "name": "sender"}
            self.root.mkdir(parents=True, exist_ok=True)
            for sid in (self.SID, "ses-oc-term"):
                _text, ref = PM.prepare_peer_message("peer body for " + sid, sender,
                                                     {"harness": "opencode", "session_id": sid, "name": None},
                                                     defer=True)
                peer_rows[sid] = ref
            self._cancel_peer_duty_for_exit(peer_rows["ses-oc-term"], "ses-oc-term")
            self.assertEqual(PM._read_pending(peer_rows["ses-oc-term"])["state"], "pending")
            owed = {}
        if scenario.startswith("lineage"):
            # Only the pending row is owed: sealed to A (`ses-oc-before`), its confirmed successor is
            # B (`ses-oc-parent`, self.SID) by a clear-succession in the pane ledger.
            sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                      "name": "sender"}
            sessions = Path(os.environ["XDG_STATE_HOME"]) / "hearting" / "session-tidy" / "sessions"
            sessions.mkdir(parents=True, exist_ok=True)
            (sessions / "pane-lineage.jsonl").write_text(json.dumps({
                "event": "succession", "source": "tidy-clear", "harness": "opencode",
                "from": "ses-oc-before", "sid": self.SID}) + "\n", encoding="utf-8")
            self.root.mkdir(parents=True, exist_ok=True)
            _text, lineage_ref = PM.prepare_peer_message(
                "lineage peer body", sender, {"harness": "opencode", "session_id": "ses-oc-before", "name": None},
                defer=True, refs=["peer-request:rq-abc123:1:request"])
            self.assertEqual(PM._read_pending(lineage_ref)["refs"], ["peer-request:rq-abc123:1:request"])
            self.assertEqual(PM.pending_delivery_recipient(PM._read_pending(lineage_ref))["session_id"], self.SID)
            owed = {}
        if scenario == "mixed":
            owed.update({"ses-oc-child": "delivery-" + "c" * 32, "ses-oc-worker": "delivery-" + "d" * 32,
                         "ses-oc-foreign": "delivery-" + "e" * 32, "ses-oc-hidden-child": "delivery-" + "f" * 32})
        if scenario in ("unavailable", "foreign-pid", "other-directory", "flaky-read"):
            # One owed peer row for the parent (plus the foreign session for
            # other-directory): the row is on disk either way, so only the ownership
            # gate / directory proof decides whether anything arms.
            sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                      "name": "sender"}
            targets = [self.SID, "ses-oc-foreign"] if scenario == "other-directory" else [self.SID]
            self.root.mkdir(parents=True, exist_ok=True)
            for sid in targets:
                _text, ref = PM.prepare_peer_message("peer body for " + sid, sender,
                                                     {"harness": "opencode", "session_id": sid, "name": None},
                                                     defer=True)
                peer_rows[sid] = ref
            owed = {}
        if scenario == "crowded":
            for number in range(1, 121):
                settled = f"delivery-{number:032x}"
                self._seed(self.SID, recipient_kind="opencode-turn", delivery_id=settled)
                PD.claim(self.root, self.SID, settled, claim_owner="fixture", lease_seconds=30)
                PD.ack(self.root, self.SID, settled, acked_by="fixture")
        for sid, delivery_id in owed.items():
            self._seed(sid, recipient_kind="opencode-turn", delivery_id=delivery_id)
        courier_rows = []
        if scenario.startswith("completion-courier"):
            # The owed completion record(s) are seeded above; the courier row is
            # what names the resting recipient sid to the rearm look.
            if scenario == "completion-courier-two":
                self._seed(self.SID, recipient_kind="opencode-turn",
                           delivery_id="delivery-" + "b" * 32)
            if scenario == "completion-courier-acked":
                did = "delivery-" + "a" * 32
                PD.claim(self.root, self.SID, did, claim_owner="fixture", lease_seconds=30)
                PD.ack(self.root, self.SID, did, acked_by="fixture")
            if scenario == "completion-courier-two":
                courier_rows = [self._courier_peer_row(
                    ["delivery-" + "a" * 32, "delivery-" + "b" * 32])]
            else:
                courier_rows = [self._courier_peer_row(["delivery-" + "a" * 32])]
            if scenario == "completion-courier-duplicate":
                courier_rows.append(self._courier_peer_row(
                    ["delivery-" + "a" * 32], body_extra="\nsecond courier copy",
                    extra_refs=["duplicate-courier-copy"]))
        if scenario == "completion-notice-row":
            # A peer row naming the same sid but produced under the
            # session-notice schema: still not a rearm candidate.
            sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012",
                      "name": "sender"}
            self.root.mkdir(parents=True, exist_ok=True)
            _text, ref = PM.prepare_peer_message(
                "session notice body", sender,
                {"harness": "opencode", "session_id": self.SID, "name": None}, defer=True)
            PM._save_pending(dict(PM._read_pending(ref), producer_binding={
                "schema": "session-notice-runtime-v1"}))
            courier_rows = [ref]
        # R2 shape: no session list and no HTTP at all. Candidates are the owed peer
        # rows in the pending store; ownership is the registration pid the JS harness
        # writes just before setup (this process stands in for the shared service,
        # exactly as the service writes its own registration at startup).

        plugin = ROOT / "adapters/opencode/plugins/hearting-guards.js"
        js = r'''
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
const plugin = (await import(pathToFileURL(PLUGIN))).default;
const prompts = [], logs = [], contextRows = [];
const hooks = new Map();
const here = process.cwd();
// The service's own argv names no session: it starts with `serve`.
const argv = carrierFs.readFileSync("/proc/self/cmdline", "utf8").split("\0").slice(0, -1);
assert.deepEqual(argv.slice(-2), ["serve", "--service"], "the process is shaped as the service");
const table = {
  "ses-oc-parent": { title: "Main work" },
  "ses-oc-sleeper": { title: "No record here" },
  "ses-oc-child": { title: "child", parentID: "ses-oc-parent" },
  "ses-oc-worker": { title: "hearting-worker-att-0000000000000000000000000000bbbb" },
  "ses-oc-foreign": { title: "elsewhere", directory: process.env.HOME },
  "ses-oc-term": { title: "Terminated peer" },
  "ses-oc-hidden-child": { title: "child the list does not mark", parentID: "ses-oc-parent" },
  ...(SCENARIO.startsWith("lineage") ? { "ses-oc-before": { title: "Before the clear" } } : {}),
};
const row = (sid) => ({ id: sid, projectID: "fixture", agent: "build", title: table[sid].title,
  ...(table[sid].parentID ? { parentID: table[sid].parentID } : {}),
  time: { created: 1, updated: 1, ...(SCENARIO === "lineage-archived" && sid === "ses-oc-before" ? { archived: 2 } : {}) }, location: { directory: table[sid].directory || here } });
const ctx = {
  location: { directory: here, project: { id: "fixture" } },
  app: { log: async (entry) => { logs.push(entry.body); } },
  session: {
    // No list: shaped as the real v2.0.32 plugin ctx. Candidates come from the
    // pending peer rows on disk; ownership is the registration pid written below.
    get: async ({ sessionID: sid }) => row(sid),
    wait: async () => {},
    prompt: async (request) => {
      prompts.push(request);
      contextRows.push({ id: "msg_" + prompts.length, time: { created: Date.now() },
                         type: "user", text: request.text, sessionID: request.sessionID });
    },
    context: async ({ sessionID }) => contextRows.filter((row) => row.sessionID === sessionID),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
};
// The shared service registers itself with its pid; this process stands in for it.
// Only the pid exists - there is no url/password because nothing dials out.
if (SCENARIO !== "unavailable") {
  const registrationDir = (process.env.XDG_STATE_HOME || ((process.env.HOME || "") + "/.local/state")) + "/opencode";
  carrierFs.mkdirSync(registrationDir, { recursive: true });
  carrierFs.writeFileSync(registrationDir + "/service.json",
    JSON.stringify({ pid: SCENARIO === "foreign-pid" ? process.pid + 424242 : process.pid }));
}
if (SCENARIO === "flaky-read") {
  // One transient read failure on the parent's pending row during the first instance's
  // setup pass; every later read succeeds.
  const { createRequire, syncBuiltinESMExports } = await import("node:module");
  const fsModule = createRequire(import.meta.url)("node:fs");
  const realRead = fsModule.readFileSync;
  let failed = 0;
  fsModule.readFileSync = function (file, ...rest) {
    if (!failed && String(file).endsWith(FLAKY_REF + ".json")) {
      failed += 1;
      const error = new Error("EIO: transient read failure");
      error.code = "EIO";
      throw error;
    }
    return realRead.call(this, file, ...rest);
  };
  syncBuiltinESMExports();
  const first = await plugin.setup(ctx);
  for (let i = 0; i < 300 && !failed; i++) await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(failed, 1, "the setup pass never read the parent's row");
  await new Promise((resolve) => setTimeout(resolve, 1500));
  assert.equal(prompts.length, 0, JSON.stringify(prompts));
  await first();
}
const cleanup = await plugin.setup(ctx);
const carrierLog = (stage, reason) => logs.some((r) =>
  r?.service === "hearting-completion-carrier" && r.extra?.stage === stage && r.extra?.reason === reason);
try {
  // No tool run and no session event: peer and completion-courier scenarios must
  // arm by the timer alone. Every other scenario expects the rearm look to leave
  // things untouched (a bare completion record or a session-notice row names no
  // candidate; lineage successors are out of its scope; ownership gates the rest),
  // so only the shared tail wait below gives a wrong arming time to show itself.
  if (SCENARIO === "peer" || SCENARIO === "other-directory" || SCENARIO === "flaky-read" || SCENARIO === "peer-terminal"
      || SCENARIO === "completion-courier" || SCENARIO === "completion-courier-duplicate" || SCENARIO === "completion-courier-two") {
    for (let i = 0; i < 300 && !prompts.length; i++) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    assert.ok(prompts.length, JSON.stringify(logs));
  }
  // Give any wrongly armed session a further tick (0.5 s here) and 1.5 s more to show itself,
  // counted from the look itself. A look that must not begin leaves nothing to wait for: 6.5 s.
  const noLook = SCENARIO === "unavailable" || SCENARIO === "foreign-pid";
  const looked = () => logs.some((r) => r?.extra?.stage === "roots");
  for (let i = 0; i < 300 && !noLook && !looked(); i++) await new Promise((resolve) => setTimeout(resolve, 50));
  if (!noLook) assert.ok(looked(), "the setup pass never looked: " + JSON.stringify(logs));
  await new Promise((resolve) => setTimeout(resolve, noLook ? 6500 : 2000));
  const armed = logs.filter((r) => r?.extra?.stage === "env").map((r) => r.extra.sessionID);
  console.log(JSON.stringify({ prompts, armed }));
} finally { await cleanup(); }
'''.replace("PLUGIN", json.dumps(str(plugin))).replace("SCENARIO", json.dumps(scenario)) \
            .replace("FLAKY_REF", json.dumps(peer_rows.get(self.SID, "")))
        js = self.admitted_plugin_script(js, selection=False, quick_look=True)
        run = subprocess.run([self.native_node(), "--input-type=module", "-e", js, "serve", "--service"],
                             env=self.env(), cwd=str(self.root), capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        result = json.loads(run.stdout.strip().splitlines()[-1])
        if scenario in ("unavailable", "foreign-pid"):
            # Ownership gate: no registration, or a registration naming another pid -
            # enumeration never runs, so the peer row waits untouched either way.
            self.assertEqual((result["prompts"], result["armed"]), ([], []))
            self.assertEqual(PM._read_pending(peer_rows[self.SID])["state"], "pending")
            return
        if scenario.startswith("lineage"):
            # R2 scope: lineage successors are not rearm candidates. The sealed original
            # A may be armed as the row's named recipient, but B is never armed or
            # prompted by the rearm look; the row stays pending for natural arming.
            self.assertNotIn(self.SID, result["armed"])
            self.assertEqual(result["prompts"], [])
            row = PM._read_pending(lineage_ref)
            self.assertEqual(row["state"], "pending", row)
            return
        if scenario == "peer-terminal":
            # A delivers and is received; B (duty cancelled for exit, row still
            # pending) is never prompted and its row/duty stay exactly as closed.
            self.assertEqual([item["sessionID"] for item in result["prompts"]], [self.SID])
            self.assertEqual(PM._read_pending(peer_rows[self.SID])["state"], "received")
            term_row = PM._read_pending(peer_rows["ses-oc-term"])
            self.assertEqual(term_row["state"], "pending", term_row)
            self.assertTrue(peer_obligations.ObligationStore().message_delivery_terminal(term_row))
            return
        if scenario in ("peer", "other-directory", "flaky-read"):
            # Candidates are enumerated from the pending rows (foreign included), so
            # rejection here is the per-session get proof doing it: directory realpath
            # mismatch, parent link, or worker identity. Only the parent arms/prompts.
            self.assertEqual([item["sessionID"] for item in result["prompts"]], [self.SID])
            self.assertEqual(result["armed"], [self.SID])
            parent_row = PM._read_pending(peer_rows[self.SID])
            self.assertEqual(parent_row["state"], "received", parent_row)
            self.assertTrue(parent_row.get("actual_message_id"), parent_row)
            for sid, ref in peer_rows.items():
                if sid != self.SID:
                    self.assertEqual(PM._read_pending(ref)["state"], "pending", sid)
            return
        if scenario.startswith("completion-courier"):
            # The courier row names the resting recipient, so the look arms it and
            # the armed carrier delivers the owed completion exactly once (two
            # courier rows for one completion, or two completions, still prompt
            # once). An already-acked record owes nothing and never prompts.
            if scenario == "completion-courier-acked":
                # The courier row is still in an owed state, so the look may arm
                # the session; what matters is that nothing is prompted again.
                self.assertEqual(result["prompts"], [])
                self.assertEqual(PD.read(self.root, self.SID, "delivery-" + "a" * 32)["state"], "acked")
                return
            self.assertEqual([item["sessionID"] for item in result["prompts"]], [self.SID])
            self.assertEqual(result["armed"], [self.SID])
            delivery_ids = ["delivery-" + "a" * 32]
            if scenario == "completion-courier-two":
                delivery_ids.append("delivery-" + "b" * 32)
            for did in delivery_ids:
                self.assertEqual(PD.read(self.root, self.SID, did)["state"], "acked", did)
            return
        if scenario == "completion-notice-row":
            # A session-notice producer row is not a rearm candidate even though
            # it names the sid: nothing arms, and the owed completion stays pending.
            self.assertEqual((result["prompts"], result["armed"]), ([], []))
            self.assertEqual(PD.read(self.root, self.SID, "delivery-" + "a" * 32)["state"], "pending")
            return
        # Bare completion scenarios (root/mixed/crowded): a completion record alone
        # carries only a recipient digest, no sid to enumerate, so it is reached by
        # natural arming only and a resting session owed only that record stays
        # untouched here.
        self.assertEqual((result["prompts"], result["armed"]), ([], []))
        for sid, delivery_id in owed.items():
            self.assertEqual(PD.read(self.root, sid, delivery_id)["state"], "pending", sid)

    # One Node process stands in for the shared service: registered with the address of its own
    # loopback server, which counts the requests that would load the project (`opens`). The timers
    # are held, so a script turns the 30 s look itself (`look`); the 5 s pass never runs.
    UNLOADED = r'''
import assert from "node:assert/strict";
import http from "node:http";
import { pathToFileURL } from "node:url";
const timers = new Map(), nativeInterval = globalThis.setInterval, nativeClear = globalThis.clearInterval;
globalThis.setInterval = (fn, ms, ...args) => {
  if (ms !== 5000 && ms !== 30000) return nativeInterval(fn, ms, ...args);
  const handle = { unref() {} };
  if (ms === 30000) timers.set(handle, fn);
  return handle;
};
globalThis.clearInterval = (handle) => { if (!timers.delete(handle)) nativeClear(handle); };
const plugin = (await import(pathToFileURL(PLUGIN))).default;
const here = process.cwd(), logs = [], prompts = [], opens = [];
let status = 200;
const server = http.createServer((request, response) => {
  opens.push([request.method, decodeURIComponent(request.url), request.headers.authorization]);
  response.writeHead(status).end("{}");
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const register = (pid) => {
  carrierFs.mkdirSync(process.env.XDG_STATE_HOME + "/opencode", { recursive: true });
  carrierFs.writeFileSync(process.env.XDG_STATE_HOME + "/opencode/service.json", JSON.stringify({
    pid, password: "fixture", url: `http://127.0.0.1:${server.address().port}` }));
};
register(process.pid);
const context = () => ({
  location: { directory: here, project: { id: "fixture" } },
  app: { log: async (entry) => { logs.push(entry.body.extra); } },
  session: {
    get: async ({ sessionID }) => ({ id: sessionID, projectID: "fixture", agent: "build", title: "Main work",
      time: { created: 1, updated: 1 }, location: { directory: here } }),
    wait: async () => {}, context: async () => [], hook: async () => {},
    prompt: async (request) => { prompts.push(request); },
  },
  tool: { hook: async () => {} }, shell: { hook: async () => {} }, permission: { hook: async () => {} },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
  } },
});
const settle = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const until = async (done) => { for (let i = 0; i < 200 && !done(); i++) await settle(50); assert.ok(done(), JSON.stringify(logs)); };
const looks = () => logs.filter((row) => row.stage === "roots").length;
// Set the plugin up as the service does for a loaded project; the answer unloads it.
const load = async () => {
  const before = looks(), unload = await plugin.setup(context());
  await until(() => looks() > before);
  await settle(100);
  return unload;
};
const look = () => { for (const fn of [...timers.values()]) fn(); };
const arrive = (name) => carrierFs.renameSync(ROWS[name], PENDING + "/" + ROWS[name].split("/").pop());
'''

    def unloaded_project(self, script, *states):
        """Run ``script`` against the real plugin; ``arrive(state)`` writes that state's row."""
        self.root.mkdir(parents=True, exist_ok=True)
        recipient = {"harness": "opencode", "session_id": self.SID, "name": None}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012", "name": "sender"}
        later = self.root / "later"
        later.mkdir()
        rows = {}
        for state in states:
            _text, ref = PM.prepare_peer_message("peer body " + state, sender, recipient, defer=True)
            if state == "ended":
                self._cancel_peer_duty_for_exit(ref, self.SID)
            elif state != "pending":
                claimed = PM.reserve_pending_herdr(ref, recipient, receipt="opencode-prompt-inflight")
                if state != "claimed":
                    begun = PM.begin_pending_write(claimed, recipient=recipient, receipt="opencode-prompt-inflight")
                    if state == "queued":
                        PM._save_pending(dict(begun, state="queued", receipt="context-api-accepted",
                                              actual_message_id="msg_old"))
            stored = PM._read_pending(ref)
            self.assertEqual((stored["state"], bool(stored.get("rpc_claim"))),
                             {"ended": ("pending", False), "claimed": ("pending", True)}.get(
                                 state, (state, state != "pending")))
            rows[state] = str(later / (ref + ".json"))
            os.replace(PM._pending_path(ref), rows[state])
            pending = str(PM._pending_path(ref).parent)
        js = self.admitted_plugin_script(
            self.UNLOADED.replace("PLUGIN", json.dumps(str(ROOT / "adapters/opencode/plugins/hearting-guards.js")))
            .replace("ROWS", json.dumps(rows)).replace("PENDING", json.dumps(pending))
            + script + "\nconsole.log(JSON.stringify({ opens, prompts, timers: timers.size, "
                       "reopen: logs.filter((row) => row.stage === \"reopen\").map((row) => row.reason) }));\n"
                       "process.exit(0);\n", selection=False)
        run = subprocess.run([self.native_node(), "--input-type=module", "-e", js, "serve", "--service"],
                             env=self.env(), cwd=str(self.root), capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        return json.loads(run.stdout.strip().splitlines()[-1])

    def test_v2_unloaded_project_is_loaded_again_once_for_a_waiting_row(self):
        # OpenCode unloads a project after 60 idle minutes, the plugin with it. The rearm timer stays:
        # the first look that finds the row asks this server for the project, once, and sends nothing
        # itself. No plugin comes up here (as after a removal), and the timer still ends.
        result = self.unloaded_project(r'''
await (await load())();
assert.equal(timers.size, 1, "only the rearm timer outlives the project");
look(); await settle(500);
assert.equal(opens.length, 0, "nothing waits");
arrive("pending");
look(); await until(() => logs.some((row) => row.stage === "reopen"));
look(); await settle(500);
''', "pending")
        auth = "Basic " + base64.b64encode(b"opencode:fixture").decode()
        self.assertEqual(result, {"opens": [["GET", f"/api/location?location[directory]={self.root}", auth]],
                                  "prompts": [], "timers": 0, "reopen": ["owed-after-unload"]})

    def test_v2_unloaded_project_is_asked_for_again_after_a_refused_load(self):
        result = self.unloaded_project(r'''
await (await load())();
arrive("pending");
status = 500; look(); await until(() => logs.some((row) => row.reason === "open-failed"));
assert.equal(timers.size, 1);
status = 200; look(); await until(() => logs.some((row) => row.reason === "owed-after-unload"));
''', "pending")
        self.assertEqual((len(result["opens"]), result["timers"]), (2, 0))

    def test_v2_unloaded_project_stays_unloaded_for_rows_that_open_no_send(self):
        # Started rows only wait for a receipt, a claimed one is being sent by its claimant, and one
        # whose duty ended is never sent: none of them may load the project again every hour.
        result = self.unloaded_project(r'''
await (await load())();
for (const state of ["queued", "unverified", "claimed", "ended"]) arrive(state);
look(); await settle(2500);
''', "queued", "unverified", "claimed", "ended")
        self.assertEqual(result, {"opens": [], "prompts": [], "timers": 1, "reopen": []})

    def test_v2_a_new_plugin_instance_takes_over_the_timer_of_the_unloaded_one(self):
        result = self.unloaded_project(r'''
await (await load())();
const [[before, oldLook]] = timers;
await load();
assert.equal(timers.has(before), false, "the earlier timer is stopped");
arrive("pending"); oldLook(); await settle(500);
''', "pending")
        self.assertEqual(result, {"opens": [], "prompts": [], "timers": 1, "reopen": []})

    def test_v2_only_the_registered_service_keeps_the_timer_or_loads_a_project(self):
        result = self.unloaded_project(r'''
const first = await load();
register(process.pid + 424242); await first();
assert.equal(timers.size, 0, "another server's process leaves no timer");
register(process.pid); await (await load())();
arrive("pending");
carrierFs.rmSync(process.env.XDG_STATE_HOME + "/opencode/service.json");
look(); await settle(500);
''', "pending")
        self.assertEqual((result["opens"], result["timers"]), ([], 1))

    def test_the_sweep_steps_claim_render_and_settle_one_record(self):
        self.seed_turn()
        roots = self.cli("roots")
        self.assertIn(str(self.root), roots)
        owed = self.cli("deliver")
        self.assertEqual([item["delivery_id"] for item in owed["records"]], ["delivery-" + "a" * 32])
        self.assertIn("att-0000000000000000000000000000bbbb", owed["text"])
        self.assertIn("Act on each required_action", owed["text"])
        self.assertEqual(self.state(), "claimed")
        self.assertEqual(self.cli("deliver")["records"], [])      # a live claim is not handed out twice
        self.assertEqual(self.cli("release", json.dumps(owed))["count"], 1)
        self.assertEqual(self.state(), "pending")
        again = self.cli("deliver")
        self.assertEqual(self.cli("ack", json.dumps(again))["count"], 1)
        self.assertEqual(self.state(), "acked")

    def test_opencode_batch_hold_ready_and_already_received_prompt_counts(self):
        held_ids = self.seed_cycle_batch(materialize_second=False, member_count=24)
        held = self.run_plugin(self.IDLE_THEN_WAIT, quick_look=True)
        self.assertEqual(held["prompts"], [])
        self.assertTrue(all(PD.read(self.root, self.SID, did)["state"] == "pending"
                            for did in held_ids[:1]))
        failure_id = self.seed_cycle_failure()
        immediate_failure = self.run_plugin(self.IDLE_THEN_WAIT)
        self.assertEqual(len(immediate_failure["prompts"]), 1)
        failure_text = immediate_failure["prompts"][0]["body"]["parts"][0]["text"]
        self.assertIn(failure_id, failure_text)
        self.assertNotIn(held_ids[0], failure_text)
        self.assertEqual(PD.read(self.root, self.SID, failure_id)["state"], "acked")
        self.assertEqual(PD.read(self.root, self.SID, held_ids[0])["state"], "pending")

        ready_ids = self.seed_cycle_batch(materialize_second=True, member_count=24)
        ready = self.run_plugin(self.IDLE_THEN_WAIT)
        self.assertEqual(len(ready["prompts"]), 1, json.dumps(ready["logs"], sort_keys=True))
        ready_text = ready["prompts"][0]["body"]["parts"][0]["text"]
        self.assertEqual(ready_text.count("HEARTING_RECEIPT_V1"), 24)
        print(f"batch24 emissions=1 wakes={len(ready['prompts'])} chars={len(ready_text)}")
        self.assertTrue(all(PD.read(self.root, self.SID, did)["state"] == "acked"
                            for did in ready_ids))

        received_ids = self.seed_cycle_batch(materialize_second=True, member_count=24)
        received_records = []
        for did in received_ids:
            claimed = PD.claim(self.root, self.SID, did, claim_owner="prior-opencode",
                               lease_seconds=30, require_generation_proof=False)
            received_records.append(PD.mark_sent_ambiguous(
                self.root, self.SID, did, claim_owner="prior-opencode"))
        native_body = SWEEP.delivery_context([(self.root, [
            {**record, SWEEP.STORAGE_KEY: self.SID} for record in received_records])])
        already_received = self.run_plugin(
            self.IDLE_THEN_WAIT, quick_look=True,
            native_messages=[{"info": {"sessionID": self.SID, "role": "user"},
                              "parts": [{"type": "text", "text": native_body}]}])
        self.assertEqual(already_received["prompts"], [])
        self.assertTrue(all(PD.read(self.root, self.SID, did)["state"] == "acked"
                            for did in received_ids))

    def test_batch_delivery_bounds_process_walks_and_batch_resolutions(self):
        ready_ids = self.seed_cycle_batch(materialize_second=True, member_count=24)
        with split_patch("dispatch_contract.attempt_process_quiescence",
                        wraps=__import__("dispatch_contract").attempt_process_quiescence) as walks, \
             mock.patch("dispatch_notice_state.resolve_delivery_batch",
                        wraps=__import__("dispatch_notice_state").resolve_delivery_batch) as resolves:
            records, _ = SWEEP.sweep_deliver(self.root, "opencode-turn", self.SID)
        self.assertEqual({record["delivery_id"] for record in records}, set(ready_ids))
        self.assertLessEqual(walks.call_count, 1)
        self.assertLessEqual(resolves.call_count, 1)

        held_ids = self.seed_cycle_batch(materialize_second=True, member_count=24)
        jobs = self.root / "jobs.log"
        lines = jobs.read_text(encoding="utf-8").splitlines()
        changed = []
        for index, line in enumerate(lines):
            fields = line.split("\t")
            if "att-opencode-2-" in fields[5]:
                attempt_id = fields[5].split("attempt_id=", 1)[1].split(",", 1)[0]
                if int(attempt_id.rsplit("-", 1)[1]) < 23:
                    fields[1] = "running"
            changed.append("\t".join(fields))
        jobs.write_text("\n".join(changed) + "\n", encoding="utf-8")
        with split_patch("dispatch_contract.attempt_process_quiescence",
                        return_value=SimpleNamespace(state="live")) as walks:
            held_records, _ = SWEEP.sweep_deliver(self.root, "opencode-turn", self.SID)
        self.assertEqual(held_records, [])
        self.assertEqual(walks.call_count, 1)
        self.assertTrue(all(PD.read(self.root, self.SID, did)["state"] == "pending"
                            for did in held_ids))

    def test_every_runtime_renders_delivered_records_with_one_text(self):
        self.seed_turn()
        records, _ = SWEEP.sweep_deliver(self.root, "opencode-turn", self.SID)
        text = SWEEP.delivery_context([(self.root, records)])
        self.assertTrue(text.startswith(SWEEP.COMPLETION_DELIVERY_HEADER))
        self.assertIn("harvest", text)      # the exact next handle the queue carrier also sends
        gate = _receipt(children=[{**_receipt()["children"][0], "required_action": "human-gate:frame-review",
                                   "reason": "/tmp/frame-summary.json"}])
        gate_record = {"delivery_id": "delivery-gate", "receipt": gate}
        text = SWEEP.delivery_context([(self.root, [gate_record])])
        self.assertTrue(text.startswith(SWEEP.GATE_DELIVERY_HEADER))
        self.assertIn("gate=frame-review", text)
        self.assertEqual(SWEEP.delivery_context([]), "")
        for hook in (ROOT / "hooks" / "dispatch-session-sweep.py",
                     ROOT / "adapters" / "codex" / "hooks" / "userprompt-lifecycle.py"):
            # Both render through the shared text, fitted to the native inline limit.
            self.assertIn("fit_inline", hook.read_text(encoding="utf-8"))

    def native_node(self):
        native_bin = self.root / "native-node"
        native_bin.mkdir(exist_ok=True)
        native_node = native_bin / "opencode"
        if not native_node.exists():
            native_node.symlink_to(shutil.which("node"))
        return str(native_node)

    # The carrier looks at a resting session every 5 s, and these drivers wait for that look.
    # In their own process it comes every 0.5 s; what one look does and may take is unchanged.
    QUICK_LOOK = r'''
const nativeInterval = globalThis.setInterval;
globalThis.setInterval = (fn, ms, ...args) => nativeInterval(fn, ms === 5000 ? 500 : ms, ...args);
globalThis.quickLook = true;
'''

    def admitted_plugin_script(self, script, *, selection=True, quick_look=False):
        # A private Node process with a synthetic process-bound TUI selection
        # and native SDK responses. The production plugin/root reader is exact.
        prelude = r'''
import * as carrierFs from "node:fs";
const ownStat = carrierFs.readFileSync("/proc/self/stat", "utf8");
const ownStart = ownStat.slice(ownStat.lastIndexOf(") ") + 2).trim().split(/\s+/)[19];
const selection = `${process.env.XDG_STATE_HOME}/hearting/tui-identity`;
carrierFs.mkdirSync(selection, {recursive: true});
if (WRITE_SELECTION) carrierFs.writeFileSync(`${selection}/${process.pid}-${ownStart}.json`, JSON.stringify({
  schema: "hearting-tui-selection-v1", sessionID: "ses-oc-parent", pid: process.pid, start: ownStart,
}));
'''.replace("WRITE_SELECTION", json.dumps(selection))
        api = '''
  get: async () => ({data: {id: "ses-oc-parent", projectID: "fixture", directory: process.cwd(),
    slug: "fixture", title: "fixture", version: "1", time: {created: 1, updated: 1}},
    response: {ok: true, status: 200}}),
  status: async () => ({data: {}, response: {ok: true, status: 200}}),
'''
        return (prelude + (self.QUICK_LOOK if quick_look else "")
                + script.replace("const session = {", "const session = {" + api, 1))

    def run_plugin(self, body, *, prompt_async="accept", restored_selector=False,
                   extra_env=None, native_messages=None, claim_change=False, claim_expire=False,
                   claim_receipt=False, late_native_text=None, quick_look=False):
        plugin = ROOT / "adapters/opencode/plugins/hearting-guards.js"
        if restored_selector:
            fixture = self.root.parent / "restored-plugin/adapters/opencode/plugins/hearting-guards.js"
            fixture.parent.mkdir(parents=True, exist_ok=True)
            source = plugin.read_text().replace("let paneNativeOrigin //", 'let paneNativeOrigin = '
                + json.dumps({"pid": 123, "start": "456", "sid": self.SID,
                              "directory": str(self.root), "state": "pending"}) + ' //')
            fixture.write_text(source)
            plugin = fixture
        js = r'''
import { pathToFileURL } from "node:url";
import { writeFileSync } from "node:fs";
import childProcess from "node:child_process";
const { AgentHarnessGuards } = await import(pathToFileURL(PLUGIN));
const prompts = [];
const logs = [];
const nativeMessages = NATIVE_MESSAGES;
let nativeReads = 0;
const session = {
  messages: async () => {
    nativeReads++;
    const claimMutation = process.env.CLAIM_CHANGE_PY || process.env.CLAIM_EXPIRE_PY;
    if (claimMutation && nativeReads === 2) {
      const changed = childProcess.spawnSync("python3", ["-c", claimMutation],
        {encoding: "utf8"});
      if (changed.status !== 0) throw new Error(changed.stderr || "claim change failed");
      if (process.env.CLAIM_RECEIPT === "1") nativeMessages.push({
        info: {sessionID: "ses-oc-parent", role: "user"},
        parts: [{type: "text", text: process.env.EXPECTED_NATIVE_TEXT}],
      });
    }
    if (nativeReads === 2 && process.env.LATE_NATIVE_TEXT) nativeMessages.push({
      info: {sessionID: "ses-oc-parent", role: "user"},
      parts: [{type: "text", text: process.env.LATE_NATIVE_TEXT}],
    });
    return {data: nativeMessages};
  }, prompt: async () => ({data: null}),
  promptAsync: async (request) => {
    prompts.push(request);
    if (MODE === "accept" || MODE === "timeout-native") nativeMessages.push({
      info: {sessionID: "ses-oc-parent", role: "user"}, parts: request.body.parts,
    });
    if (MODE.startsWith("timeout")) throw new Error("carrier-timeout");
    return MODE === "accept" ? {data: undefined, response: {ok: true, status: 204}} : {error: {name: "NotFound"}, response: {ok: false, status: 404}};
  },
};
if (MODE === "absent") delete session.promptAsync;
process.env.HERDR_PANE_ID = "";
const hooks = await AgentHarnessGuards({client: {app: {log: async (entry) => { logs.push(entry.body); }}, session}, directory: process.cwd()});
const settle = async () => { for (let i = 0; i < 100 && !globalThis.done; i++) await new Promise(r => setTimeout(r, 50)); };
BODY
hooks.dispose();
console.log(JSON.stringify({prompts, logs}));
'''.replace("MODE", json.dumps(prompt_async)).replace("BODY", body).replace("PLUGIN", json.dumps(str(plugin))).replace(
            "NATIVE_MESSAGES", json.dumps(native_messages or []))
        env = self.env()
        if late_native_text is not None:
            env["LATE_NATIVE_TEXT"] = late_native_text
        if claim_change or claim_expire:
            record = {**PD.read(self.root, self.SID, "delivery-" + "a" * 32),
                      SWEEP.STORAGE_KEY: self.SID}
            record["attempts"] += 1  # deliver claims before rendering the native body.
            native_body = SWEEP.delivery_context([(self.root, [record])])
            env.update(CLAIM_RECEIPT="1" if claim_receipt else "0",
                       EXPECTED_NATIVE_TEXT=native_body)
        if claim_change:
            env["CLAIM_CHANGE_PY"] = (
                    "import os,sys; from pathlib import Path; "
                    "sys.path.insert(0, str(Path(os.environ['AGENT_HOME'])/'utilities')); "
                    "import dispatch_pending_delivery as p; "
                    "root=Path(os.environ['HARNESS_STATE_ROOT']); sid='ses-oc-parent'; "
                    "did='delivery-'+'a'*32; row=p.read(root,sid,did); "
                    "p.reclaim(root,sid,did,now_ns=row['claim_deadline_ns']+1); "
                    "p.claim(root,sid,did,claim_owner='replacement-carrier',lease_seconds=30,"
                    "require_generation_proof=False)")
        if claim_expire:
            env["CLAIM_EXPIRE_PY"] = (
                "import json,os,sys,time; from pathlib import Path; "
                "sys.path.insert(0, str(Path(os.environ['AGENT_HOME'])/'utilities')); "
                "import dispatch_pending_delivery as p; "
                "root=Path(os.environ['HARNESS_STATE_ROOT']); sid='ses-oc-parent'; "
                "did='delivery-'+'a'*32; row=p.read(root,sid,did); "
                "owner=row['claim_owner']; identity=p.received_ack_identity(row,sid,did); "
                "path=p.record_path(root,sid,did); raw=json.loads(path.read_text(encoding='utf-8')); "
                "raw['claim_deadline_ns']=time.monotonic_ns()-1; "
                "path.write_text(json.dumps(raw),encoding='utf-8'); "
                "after=p.read(root,sid,did); "
                "assert after['claim_owner']==owner and "
                "p.received_ack_identity(after,sid,did)==identity")
        if extra_env:
            env.update(extra_env)
        run = subprocess.run([self.native_node(), "--input-type=module", "-e",
                              self.admitted_plugin_script(js, quick_look=quick_look)],
                             env=env, cwd=str(self.root),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout.strip().splitlines()[-1])

    IDLE_THEN_WAIT = r'''
const out = {env: {}};
await hooks["shell.env"]({sessionID: "ses-oc-parent"}, out);
globalThis.carrierEnv = out.env.AGENT_PARENT_COMPLETION_CARRIER;
await hooks.event({event: {type: "session.idle", properties: {sessionID: "ses-oc-parent"}}});
// With a quick look: the idle event's pass and a timer's pass both ended without a prompt.
const twoPassesEnded = () => globalThis.quickLook && logs.filter(row => row.service === "hearting-completion-carrier"
  && row.extra?.stage === "skip" && row.extra?.reason !== "delivery-in-flight").length >= 2;
for (let i = 0; i < 200 && !twoPassesEnded(); i++) {
  await new Promise(r => setTimeout(r, 50));
  if (prompts.length || logs.some(row => row.service === "hearting-completion-carrier"
      && row.extra?.stage === "settle" && row.extra?.reason === "native-receipt-before-send")) break;
}
if (prompts.length) {
  for (let i = 0; i < 200; i++) {
    if (logs.some(row => row.service === "hearting-completion-carrier"
        && row.extra?.stage === "settle"
        && ["native-receipt", "release-fallback", "sent-unobserved-held"].includes(row.extra?.reason))) break;
    await new Promise(r => setTimeout(r, 50));
  }
}
console.log(JSON.stringify({carrierEnv: globalThis.carrierEnv}));
'''

    def test_an_idle_parent_gets_its_record_as_its_next_turn_and_the_record_is_acked(self):
        self.seed_turn()
        result = self.run_plugin(self.IDLE_THEN_WAIT)
        self.assertEqual(len(result["prompts"]), 1)
        request = result["prompts"][0]
        self.assertEqual(request["path"], {"id": self.SID})
        self.assertNotIn("noReply", request["body"])      # a turn, not a silent insert
        self.assertIn("att-0000000000000000000000000000bbbb", request["body"]["parts"][0]["text"])
        self.assertEqual(self.state(), "acked")
        carrier = [item["extra"] for item in result["logs"] if item["service"] == "hearting-completion-carrier"]
        self.assertIn(("claim", "claimed"), [(item["stage"], item["reason"]) for item in carrier])
        self.assertIn(("prompt", "accepted"), [(item["stage"], item["reason"]) for item in carrier])
        self.assertTrue(all("text" not in item for item in carrier))

    def test_actual_transport_revalidates_after_helper_stdout_before_prompt(self):
        """Mutate real lineage after the asynchronous helper has flushed its result.

        The imported committed plugin and both transport implementations are
        exact. Only the private helper entrypoint adds deterministic scheduling.
        """
        ids = self.seed_cycle_batch()
        runtime = self.root.parent / "transport-runtime"
        (runtime / "utilities").mkdir(parents=True)
        for name in ("core", "adapters", "hooks", "tools"):
            (runtime / name).symlink_to(ROOT / name, target_is_directory=True)
        for path in (ROOT / "utilities").iterdir():
            if path.name != "dispatch_session_sweep.py":
                (runtime / "utilities" / path.name).symlink_to(path, target_is_directory=path.is_dir())
        helper = runtime / "utilities/dispatch_session_sweep.py"
        helper.write_text(
            "import sys\nfrom pathlib import Path\n"
            + "sys.path.insert(0, " + repr(str(ROOT / "utilities")) + ")\n"
            + "import dispatch_session_sweep as sweep\nimport session_tidy as tidy\n"
            + "code = sweep.main(sys.argv[1:])\n"
            + "marker = Path(" + repr(str(runtime / "changed")) + ")\n"
            + "if sys.argv[1] == 'settle' and not marker.exists():\n"
            + "    marker.touch()\n"
            + "    tidy._append_ledger_entry(tidy.Seat('pane', 'transport-successor'), "
            + repr(dict(event="succession", source="tidy-clear", harness="opencode",
                        sid="ses-oc-current-C", **{"from": self.SID}, ts=1)) + ")\n"
            + "sys.exit(code)\n")
        result = self.run_plugin(self.IDLE_THEN_WAIT.replace(
            'row.extra?.reason === "native-receipt-before-send"',
            '["native-receipt-before-send", "effect-boundary-withheld"].includes(row.extra?.reason)'),
            extra_env={"AGENT_HOME": str(runtime)})
        self.assertTrue((runtime / "changed").exists())
        self.assertEqual(result["prompts"], [])
        self.assertTrue(any(row.get("extra", {}).get("reason") == "effect-boundary-withheld"
                            for row in result["logs"]))
        self.assertEqual([PD.read(self.root, self.SID, did)["state"] for did in ids], ["pending"] * 2)
        with mock.patch("dispatch_seat_handover.pane_seat", return_value=SimpleNamespace(
                kind="pane", key="transport-successor")):
            current, _ = SWEEP.sweep_deliver(self.root, "opencode-turn", "ses-oc-current-C")
        self.assertEqual([record["delivery_id"] for record in current], ids)
        self.assertEqual(SWEEP.ack_delivered(self.root, "ses-oc-current-C", current,
                                            acked_by="fixture-exact-receipt"), 2)
        self.assertTrue(all(PD.read(self.root, "ses-oc-current-C", did) is None for did in ids))

    def test_retained_run_notice_uses_busy_to_idle_prompt_async_and_exact_native_receipt(self):
        import importlib.util
        import session_notice
        from peer_obligations import ObligationStore
        jobs = self.root / "jobs.log"
        with mock.patch("peer_obligations.ensure_normal_runner", return_value=False), \
                mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False):
            notice = session_notice.notify("opencode", self.SID, key="checkpoint:run-1:slot-1",
                subject="experiment checkpoint", text="run=run-1; ETA total 2h",
                route_id="route-fixture", jobs=jobs)
        duty, = ObligationStore(self.root).list(kinds={"run-notice"})
        body = r'''
const out = {env: {}};
await hooks["shell.env"]({sessionID: "ses-oc-parent"}, out);
await hooks.event({event: {type: "session.status", properties: {
  sessionID: "ses-oc-parent", status: {type: "busy"}}}});
await new Promise(r => setTimeout(r, 100));
if (prompts.length) throw new Error("busy OpenCode session was prompted");
await hooks.event({event: {type: "session.idle", properties: {sessionID: "ses-oc-parent"}}});
for (let i = 0; i < 200 && !prompts.length; i++) await new Promise(r => setTimeout(r, 50));
hooks.dispose();
console.log(JSON.stringify({prompts, logs}));
'''
        result = self.run_plugin(body)
        self.assertEqual(len(result["prompts"]), 1)
        sent_text = result["prompts"][0]["body"]["parts"][0]["text"]
        self.assertIn(SWEEP.NOTICE_DELIVERY_HEADER, sent_text)
        self.assertIn("run=run-1", sent_text)
        stored = PD.read(self.root, self.SID, notice["delivery_id"])
        self.assertEqual(stored["state"], "acked")
        self.assertEqual(stored["attempt_ids"], [])

        spec = importlib.util.spec_from_file_location(
            "run_notice_steward", ROOT / "utilities" / "peer-steward.py")
        steward = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(steward)
        store = ObligationStore(self.root)
        steward._reconcile_obligations(store,
            duties=steward._runner_duties(store, [duty]))
        self.assertEqual(store.get(duty["id"])["state"], "complete")

    def test_native_receipt_from_another_carrier_suppresses_prompt_async(self):
        import dispatch_recipient_receipt as recipient_receipt
        self.seed_turn()
        did = "delivery-" + "a" * 32
        PD.claim(self.root, self.SID, did, claim_owner="other-carrier", lease_seconds=30,
                 require_generation_proof=False)
        PD.mark_sent_ambiguous(self.root, self.SID, did, claim_owner="other-carrier")
        current = PD.read(self.root, self.SID, did)
        marker = recipient_receipt.receipt_marker(current, self.SID)
        carrier_body = SWEEP.delivery_context([
            (self.root, [{**current, SWEEP.STORAGE_KEY: self.SID}])])
        self.assertIn("\n" + marker, carrier_body)
        messages = [{"info": {"sessionID": self.SID, "role": "user"},
                     "parts": [{"type": "text", "text": carrier_body}]}]
        result = self.run_plugin(self.IDLE_THEN_WAIT, native_messages=messages, quick_look=True)
        self.assertEqual(result["prompts"], [])
        self.assertEqual(self.state(), "acked")
        self.assertEqual(PD.read(self.root, self.SID, did)["attempts"], 1)

    def test_old_completion_body_is_acked_before_an_expired_claim_can_be_reused(self):
        receipt = _receipt()
        child = receipt["children"][0]
        child.update(status="done", reason="terminal-failure-or-unclosed",
                     required_action="inspect-done-failure", delivery_classification="attention")
        self.seed_turn(receipt=receipt)
        did = "delivery-" + "a" * 32
        record = self._mark_sent_ambiguous(did)
        batch = [(self.root, [{**record, SWEEP.STORAGE_KEY: self.SID}])]
        jobs = self.root / "jobs.log"
        row = (_provider_failure_row(child["attempt_id"]) + f",parent_sid={self.SID},"
               f"parent_harness=opencode,parent_completion_delivery=opencode-turn,delivery_id={did}")
        jobs.write_text(row + "\n")
        shipped = SWEEP.delivery_context(batch)
        jobs.write_text(row + ",provider_failure_kind=cyberPolicy\n")
        first = SWEEP.delivery_context(batch)
        self.assertIn("was cyberPolicy.", first)
        jobs.write_text(row + ",provider_failure_kind=serverOverloaded\n")
        current = SWEEP.delivery_context(batch)
        self.assertIn("was serverOverloaded.", current)
        marker = next(line for line in shipped.splitlines() if line.startswith("HEARTING_RECEIPT_V1 "))
        self.assertIn(marker, first)
        self.assertIn(marker, current)

        def native(text, session=self.SID):
            return [{"info": {"sessionID": session, "role": "user"},
                     "parts": [{"type": "text", "text": text}]}]

        for bad in (native(first), native(shipped + " edited"), native(shipped, "wrong-session"),
                    native(shipped.replace(marker, marker.rsplit(" ", 1)[0] + " " + "0" * 64))):
            self.assertEqual(SWEEP._opencode_delivery_expectations(
                [self.root], "opencode-turn", self.SID, bad), [])
        for text in (shipped, current):
            matches = SWEEP._opencode_delivery_expectations(
                [self.root], "opencode-turn", self.SID, native(text))
            self.assertEqual([match["text"] for match in matches], [text])

        self._expire_ambiguous([did])
        result = self.deliver_in_process(messages=native(shipped))
        self.assertEqual((result["text"], result["records"]), ("", []))
        final = PD.read(self.root, self.SID, did)
        self.assertEqual((final["state"], final["attempts"]), ("acked", 1))

    def test_refused_unit_leg_body_with_the_old_tail_is_acked_by_the_opencode_sweep(self):
        # The body main delivered at 47729d417 for a refused unit leg (provider line with the old
        # tail) must still validate as an already-delivered/OpenCode body and ACK, not redeliver.
        receipt = _receipt()
        attempt = "att-refused-unit-leg"
        receipt["children"][0].update(
            attempt_id=attempt, status="done", reason="terminal-failure-or-unclosed",
            required_action="inspect-done-failure", delivery_classification="attention")
        did = "delivery-" + "b" * 32
        self.seed_turn(receipt=receipt, attempt_ids=[attempt], delivery_id=did,
                       row_revisions={attempt: "deadbeef"})
        record = self._mark_sent_ambiguous(did)
        batch = [(self.root, [{**record, SWEEP.STORAGE_KEY: self.SID}])]
        jobs = self.root / "jobs.log"
        jobs.write_text(_refused_unit_leg_row(
            self.root, attempt, parent_sid=self.SID, parent_harness="opencode",
            parent_completion_delivery="opencode-turn", delivery_id=did) + "\n")
        current = SWEEP.delivery_context(batch)
        self.assertIn(f"Provider failure for {attempt} was cyberPolicy.", current)
        self.assertIn(_REFUSED_TAIL_NEW, current)
        delivered = current.replace(_REFUSED_TAIL_NEW, _REFUSED_TAIL_OLD)
        self.assertNotEqual(delivered, current)

        def native(text, session=self.SID):
            return [{"info": {"sessionID": session, "role": "user"},
                     "parts": [{"type": "text", "text": text}]}]

        matches = SWEEP._opencode_delivery_expectations(
            [self.root], "opencode-turn", self.SID, native(delivered))
        self.assertEqual([match["text"] for match in matches], [delivered])
        self._expire_ambiguous([did])
        result = self.deliver_in_process(messages=native(delivered))
        self.assertEqual((result["text"], result["records"]), ("", []))
        final = PD.read(self.root, self.SID, did)
        self.assertEqual((final["state"], final["attempts"]), ("acked", 1))

    def test_claim_change_between_deliver_and_settle_without_receipt_never_sends(self):
        self.seed_turn()
        result = self.run_plugin(self.IDLE_THEN_WAIT, claim_change=True)
        self.assertEqual(result["prompts"], [])
        current = PD.read(self.root, self.SID, "delivery-" + "a" * 32)
        self.assertEqual(current["state"], "claimed")
        self.assertEqual(current["claim_owner"], "replacement-carrier")
        self.assertEqual(self.state(), "claimed")

    def test_exact_native_receipt_settles_after_claim_owner_changes(self):
        self.seed_turn()
        result = self.run_plugin(self.IDLE_THEN_WAIT, claim_change=True, claim_receipt=True)
        self.assertEqual(result["prompts"], [])
        self.assertEqual(self.state(), "acked")

    def test_expired_original_claim_does_not_send_and_remains_reclaimable(self):
        self.seed_turn()
        stale = self.run_plugin(self.IDLE_THEN_WAIT, claim_expire=True)
        self.assertEqual(stale["prompts"], [])
        record = PD.read(self.root, self.SID, "delivery-" + "a" * 32)
        self.assertEqual(record["state"], "claimed")
        self.assertLessEqual(record["claim_deadline_ns"], time.monotonic_ns())
        self.assertTrue(any(item.get("extra", {}).get("reason") == "native-receipt-before-send"
                            for item in stale["logs"]))

        fallback = self.run_plugin(self.IDLE_THEN_WAIT)
        self.assertEqual(len(fallback["prompts"]), 1)
        self.assertEqual(self.state(), "acked")

    def test_exact_native_receipt_settles_after_claim_deadline_expires(self):
        self.seed_turn()
        result = self.run_plugin(self.IDLE_THEN_WAIT, claim_expire=True, claim_receipt=True)
        self.assertEqual(result["prompts"], [])
        self.assertEqual(self.state(), "acked")
        settled = [item["extra"] for item in result["logs"]
                   if item.get("extra", {}).get("reason") == "native-receipt-before-send"]
        self.assertTrue(any(item.get("received") == 1 and item.get("acked") == 1
                            for item in settled))

    def test_preclaim_recognizes_exact_native_body_with_historical_attempt_count(self):
        self.seed_turn()
        did = "delivery-" + "a" * 32
        first = self._mark_sent_ambiguous(did)
        first_body = SWEEP.delivery_context([
            (self.root, [{**first, SWEEP.STORAGE_KEY: self.SID}])])
        self._expire_ambiguous([did])
        second = PD.claim(self.root, self.SID, did, claim_owner="second-carrier",
                          lease_seconds=30, require_generation_proof=False)
        self.assertEqual((first["attempts"], second["attempts"]), (1, 2))
        first_body = _previous_native_body(first_body)
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": first_body}]}]

        result = self.cli("deliver", json.dumps({"messages": native}))

        self.assertEqual(result["records"], [])
        self.assertEqual(result["text"], "")
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "acked")
        self.assertEqual(PD.read(self.root, self.SID, did)["attempts"], 2)

    def test_completion_notice_original_body_survives_refusal_changes_ack_retry_and_reclaim(self):
        import dispatch_supervision as supervision
        import dispatch_terminal_commit as terminal
        fixture = _load("opencode_recorded_notice_fixture", HERE / "dispatch_notice_state.test.py")
        jobs, meta, request = fixture.recorded_owner_fixture(self.root, carrier="opencode-turn", session=self.SID)
        terminal._record_attempt(request, "producer-finalize-failed", "output-invalid: locator-invalid-component:artifacts/first|bad")
        notice = supervision.materialize(jobs, {"att-owner"}, reason="workflow-completion-pending")[0]
        handed = self.deliver_in_process()
        did = notice["delivery_id"]
        self.assertIn("first|bad", handed["text"])
        self.assertNotIn(SWEEP.NOTICE_CONTEXT_KEY, json.dumps(handed))
        # The native carrier still has its exact handed body after diagnosis changes.
        terminal._record_attempt(request, "output-invalid", "locator-invalid-component:artifacts/second|bad")
        path = terminal._commit_state_path(request)
        state = json.loads(path.read_text())
        state["state"] = "route-closed"
        path.write_text(json.dumps(state))
        self._expire_ambiguous([did])
        PD.claim(self.root, self.SID, did, claim_owner="second-carrier", lease_seconds=30, require_generation_proof=False)
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": handed["text"]}]}]
        with mock.patch.object(PD, "ack_received", side_effect=PD.PendingDeliveryError("fixture-ack-failed")):
            failed_ack = self.settle_at(handed, time.monotonic_ns(), messages=native)
        self.assertEqual(failed_ack["received_ids"], [did])
        self.assertEqual(failed_ack["records"], [])
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "claimed")
        retried = self.settle_at(handed, time.monotonic_ns(), messages=native)
        self.assertEqual(retried["received_ids"], [did])
        self.assertEqual(retried["records"], [])
        self.assertEqual((PD.read(self.root, self.SID, did)["state"], PD.read(self.root, self.SID, did)["attempts"]), ("acked", 2))

    def test_previous_completion_notice_wording_requires_the_exact_historical_body(self):
        import dispatch_supervision as supervision
        import dispatch_terminal_commit as terminal
        fixture = _load("opencode_previous_notice_fixture", HERE / "dispatch_notice_state.test.py")
        jobs, meta, request = fixture.recorded_owner_fixture(self.root, carrier="opencode-turn", session=self.SID)
        terminal._record_attempt(request, "output-invalid", "locator-invalid-component:artifacts/first|bad")
        notice = supervision.materialize(jobs, {"att-owner"}, reason="workflow-completion-pending")[0]
        handed = self.deliver_in_process()
        previous = _previous_native_body(SWEEP.notice_text.under_first_line(handed["text"])).replace("The last recorded closure refusal is ", "The latest closure refusal is ")
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": previous + " forged"}]}]
        self.assertEqual(SWEEP._opencode_delivery_expectations([self.root], "opencode-turn", self.SID, native), [])
        native[0]["parts"][0]["text"] = previous
        result = self.deliver_in_process(messages=native)
        self.assertEqual(result["records"], [])
        self.assertEqual(PD.read(self.root, self.SID, notice["delivery_id"])["state"], "acked")

    def deliver_in_process(self, messages=None):
        output = io.StringIO()
        with mock.patch.object(SWEEP, "_state_roots", return_value=[self.root]), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"messages": messages or []}))), \
                contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main([
                "deliver", "--recipient-kind", "opencode-turn", "--session", self.SID,
            ]), 0)
        return json.loads(output.getvalue())

    def test_projected_parent_close_body_survives_settle_and_its_native_receipt_settles(self):
        self.seed_turn()
        did = "delivery-" + "a" * 32
        with mock.patch("dispatch_notice_state.project_parent_close",
                        side_effect=_project_settled_close):
            delivered = self.deliver_in_process()
            self.assertEqual(len(delivered["records"]), 1)
            claimed = PD.read(self.root, self.SID, did)
            self.assertEqual(delivered["records"][0]["immutable_identity"],
                             PD.received_ack_identity(claimed, self.SID, did))
            self.assertIn("required_action=advance-completed", delivered["text"])
            self.assertNotIn("inspect-done-failure", delivered["text"])
            # No native receipt yet: the body re-rendered for the send is the same projected body.
            before_send = self.settle_at(delivered, time.monotonic_ns())
            self.assertEqual(before_send["text"], delivered["text"])
            native = [{"info": {"sessionID": self.SID, "role": "user"},
                       "parts": [{"type": "text", "text": before_send["text"]}]}]
            observed = self.settle_at(before_send, time.monotonic_ns(), messages=native)
        self.assertEqual(observed["received_ids"], [did])
        self.assertEqual(self.state(), "acked")

    def test_historical_blocked_notice_matches_after_a_reply_is_retained(self):
        import dispatch_completion_join as join
        from route_identity import route_hash, route_id_from_hash

        aid = fixture_processes.unique_attempt_id("att-owner")
        attempt = {"attempt_id": aid, "status": "done", "readiness": "ready", "reason": "completed",
                   "required_action": "inspect-done-failure", "delivery_classification": "attention"}
        record = self.seed_turn(receipt=_receipt(children=[attempt]), attempt_ids=[aid],
                                row_revisions={aid: "deadbeef"})
        record = {**self._mark_sent_ambiguous(record["delivery_id"]), SWEEP.STORAGE_KEY: self.SID}
        route = {"work_request": {"text": "Choose the policy.", "owner_harness": "codex"}}
        route["route_hash"] = route_hash(route)
        route["route_id"] = route_id_from_hash(route["route_hash"])
        path = self.root / "route.json"
        path.write_text(json.dumps(route))
        row = join.ChildRow(0, "done", "owner", aid, "now\tdone\t/r\t/w\towner\t", {
            "attempt_id": aid, "dispatch_depth": "1", "worker_type": "owner", "note": "dead-worker-blocked",
            "route_file": str(path), "route_id": route["route_id"], "route_hash": route["route_hash"],
        })
        batches = [(self.root, [record])]
        with mock.patch.object(join, "exact_attempt_row", return_value=row):
            sent = SWEEP.delivery_context(batches)
            self.assertIn("ask the person only what they must decide", sent)
            with mock.patch("dispatch_replacement._retained_corrections", return_value=[{"text": "Proceed."}]):
                self.assertNotIn("ask the person only what they must decide", SWEEP.delivery_context(batches))
                native = [{"info": {"sessionID": self.SID, "role": "user"},
                           "parts": [{"type": "text", "text": sent}]}]
                matches = SWEEP._opencode_delivery_expectations([self.root], "opencode-turn", self.SID, native)
                self.assertEqual([match["text"] for match in matches], [sent])
                native[0]["parts"][0]["text"] += " "
                self.assertEqual(SWEEP._opencode_delivery_expectations(
                    [self.root], "opencode-turn", self.SID, native), [])

    def test_projected_historical_body_is_recognized_before_a_second_claim_sends(self):
        self.seed_turn()
        did = "delivery-" + "a" * 32
        with mock.patch("dispatch_notice_state.project_parent_close",
                        side_effect=_project_settled_close):
            first_body = self.deliver_in_process()["text"]
            self.assertIn("required_action=advance-completed", first_body)
            self._expire_ambiguous([did])
            PD.claim(self.root, self.SID, did, claim_owner="second-carrier",
                     lease_seconds=30, require_generation_proof=False)
            native = [{"info": {"sessionID": self.SID, "role": "user"},
                       "parts": [{"type": "text", "text": first_body}]}]
            result = self.deliver_in_process(messages=native)
        self.assertEqual(result["records"], [])
        current = PD.read(self.root, self.SID, did)
        self.assertEqual((current["state"], current["attempts"]), ("acked", 2))

    def test_late_first_claim_receipt_settles_before_second_claim_prompt_async(self):
        self.seed_turn()
        did = "delivery-" + "a" * 32
        first = self._mark_sent_ambiguous(did)
        first_body = SWEEP.delivery_context([
            (self.root, [{**first, SWEEP.STORAGE_KEY: self.SID}])])
        self._expire_ambiguous([did])

        result = self.run_plugin(self.IDLE_THEN_WAIT, late_native_text=first_body)

        self.assertEqual(result["prompts"], [])
        current = PD.read(self.root, self.SID, did)
        self.assertEqual(current["state"], "acked")
        self.assertEqual(current["attempts"], 2)
        settled = [item["extra"] for item in result["logs"]
                   if item.get("extra", {}).get("reason") == "native-receipt-before-send"]
        self.assertTrue(any(item.get("received") == 1 and item.get("acked") == 1
                            for item in settled))

    def test_second_claim_without_original_receipt_keeps_normal_prompt_fallback(self):
        self.seed_turn()
        did = "delivery-" + "a" * 32
        self._mark_sent_ambiguous(did)
        self._expire_ambiguous([did])

        result = self.run_plugin(self.IDLE_THEN_WAIT)

        self.assertEqual(len(result["prompts"]), 1)
        self.assertIn("attempts=2", result["prompts"][0]["body"]["parts"][0]["text"])
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "acked")

    def test_impossible_historical_attempt_count_does_not_ack_current_claim(self):
        self.seed_turn()
        did = "delivery-" + "a" * 32
        first = self._mark_sent_ambiguous(did)
        first_body = SWEEP.delivery_context([
            (self.root, [{**first, SWEEP.STORAGE_KEY: self.SID}])])
        self._expire_ambiguous([did])
        handed = self.cli("deliver")
        self.assertEqual(handed["records"][0]["immutable_identity"]["delivery_id"], did)
        impossible = first_body.replace("attempts=1", "attempts=3")
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": impossible}]}]

        result = self.cli("settle", json.dumps({**handed, "messages": native}))

        self.assertEqual(result["received_ids"], [])
        self.assertEqual(result["text"], handed["text"])
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "claimed")

    def test_historical_receipt_ack_failure_suppresses_send_and_retries_ack(self):
        self.seed_turn()
        did = "delivery-" + "a" * 32
        first = self._mark_sent_ambiguous(did)
        first_body = SWEEP.delivery_context([
            (self.root, [{**first, SWEEP.STORAGE_KEY: self.SID}])])
        self._expire_ambiguous([did])
        handed = self.cli("deliver")
        first_body = _previous_native_body(first_body)
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": first_body}]}]

        with mock.patch.object(PD, "ack_received", side_effect=OSError("simulated ACK write failure")):
            failed_ack = self.settle_at(handed, time.monotonic_ns(), messages=native)
        self.assertEqual(failed_ack["received_ids"], [did])
        self.assertEqual(failed_ack["text"], "")
        self.assertEqual(failed_ack["records"], [])
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "claimed")

        retry = self.settle_at(handed, time.monotonic_ns(), messages=native)
        self.assertEqual(retry["received_ids"], [did])
        self.assertEqual(retry["settled_count"], 1)
        self.assertEqual(retry["text"], "")
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "acked")

    def test_prior_batch_settles_after_unrelated_pending_addition_and_sends_only_new_record(self):
        import dispatch_recipient_receipt as recipient_receipt
        first_id = "delivery-" + "a" * 32
        second_id = "delivery-" + "b" * 32
        third_id = "delivery-" + "c" * 32
        self.seed_turn()
        self._seed(self.SID, recipient_kind="opencode-turn", delivery_id=second_id,
                   route_id="rt-second")
        self._seed(self.SID, recipient_kind="opencode-turn", delivery_id=third_id,
                   route_id="rt-third")
        first = self._mark_sent_ambiguous(first_id)
        second = self._mark_sent_ambiguous(second_id)
        # The prior carrier's body preserves its original order even though the
        # current directory enumeration presents these records as A then B.
        prior_body = SWEEP.delivery_context([
            (self.root, [{**second, SWEEP.STORAGE_KEY: self.SID},
                         {**first, SWEEP.STORAGE_KEY: self.SID}])])
        prior_body = _previous_native_body(prior_body)
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": prior_body}]}]

        result = self.run_plugin(self.IDLE_THEN_WAIT, native_messages=native)

        self.assertEqual(len(result["prompts"]), 1)
        sent_body = result["prompts"][0]["body"]["parts"][0]["text"]
        self.assertIn(third_id, sent_body)
        self.assertNotIn(first_id, sent_body)
        self.assertNotIn(second_id, sent_body)
        for delivery_id in (first_id, second_id, third_id):
            self.assertEqual(PD.read(self.root, self.SID, delivery_id)["state"], "acked")
        self.assertNotIn(recipient_receipt.receipt_marker(first, self.SID), sent_body)
        self.assertNotIn(recipient_receipt.receipt_marker(second, self.SID), sent_body)

    def test_previous_full_completion_body_matches_exactly_with_frozen_renderer(self):
        self.seed_turn()
        record = self._mark_sent_ambiguous("delivery-" + "a" * 32)
        current_followup = (_current_runtime_v1_followup() +
                            "\nprior next-action handle\n\n" +
                            SWEEP.NOTICE_DELIVERY_HEADER + "\nquoted payload header")
        with mock.patch.object(SWEEP, "_followup", return_value=current_followup):
            current = SWEEP.delivery_context([(self.root, [{**record, SWEEP.STORAGE_KEY: self.SID}])])
            previous = current.replace(SWEEP.COMPLETION_DELIVERY_HEADER,
                                       _FROZEN_COMPLETION_DELIVERY_HEADER, 1)
            legacy = current.replace(SWEEP.COMPLETION_DELIVERY_HEADER,
                                     _FROZEN_LEGACY_COMPLETION_DELIVERY_HEADER, 1).replace(
                                         _current_runtime_v1_followup(),
                                         _FROZEN_LEGACY_RUNTIME_V1_FOLLOWUP, 1)
            previous_short = previous.replace(
                _current_runtime_v1_followup(),
                _FROZEN_PREVIOUS_RUNTIME_V1_FOLLOWUP, 1)
            for version, body in (("current", current),
                                  ("previous-short", previous_short),
                                  ("legacy-long", legacy)):
                with self.subTest(version=version):
                    messages = [{"info": {"sessionID": self.SID, "role": "user"},
                                 "parts": [{"type": "text", "text": body}]}]
                    accepted = SWEEP._opencode_delivery_expectations(
                        [self.root], "opencode-turn", self.SID, messages)
                    self.assertEqual(len(accepted), 1)
                    self.assertEqual(accepted[0]["text"], body)
                    for altered in (body + " ", body.replace("prior next-action handle", "tampered"),
                                    body.replace(SWEEP.NOTICE_DELIVERY_HEADER,
                                                 _FROZEN_NOTICE_DELIVERY_HEADER, 1)):
                        messages[0]["parts"][0]["text"] = altered
                        self.assertEqual(SWEEP._opencode_delivery_expectations(
                            [self.root], "opencode-turn", self.SID, messages), [])

    def test_a_finished_work_delivery_has_one_line_for_the_window_and_the_same_full_text_for_the_agent(self):
        import dispatch_completion_join as JOIN
        import route_parent_close
        import work_intent
        from types import SimpleNamespace
        # status="done": a real row always carries it, and the receipt-wide blocker-line
        # suppression (#2324) reads it for every child before rendering.
        owner = SimpleNamespace(status="done", metadata={"dispatch_depth": "1", "worker_type": "owner",
                                          "workflow_completion": "runtime-v1"})
        summary = ("[완료 요약] autopilot-code · route rt-example\n의도: 받는 창에 찍히는 글을 줄인다\n"
                   "결과: 끝남 — 실패·못 한 것 있음(아래)\n비용: 걸린 시간 12m 30s · 토큰 알 수 없음\n산출물: 없음")
        did = "delivery-" + "9" * 32
        self.seed_turn(delivery_id=did, receipt=_receipt(children=[{
            "attempt_id": "att-0000000000000000000000000000cccc", "status": "done",
            "readiness": "ready", "reason": "completed",
            "required_action": "advance-completed", "harness": "claude",
            "delivery_classification": "completion"}]))
        record = {**self._mark_sent_ambiguous(did), SWEEP.STORAGE_KEY: self.SID}
        korean = work_intent._ui_text().translator("ko")
        with mock.patch.object(JOIN, "exact_attempt_row", return_value=owner), \
                mock.patch.object(route_parent_close, "row_requested", return_value=False), \
                mock.patch.object(work_intent, "ui_translator", return_value=korean), \
                mock.patch.object(work_intent, "sealed_summary", return_value=summary):
            full = SWEEP.delivery_context([(self.root, [record])])
            line = SWEEP.delivery_display_text([(self.root, [record])])
        self.assertEqual(line, "↳ 작업 끝: 받는 창에 찍히는 글을 줄인다 — 끝남 — 실패·못 한 것 있음 (12분 30초)")
        # the agent's text is the one it always got: header, receipt marker, follow-up and summary
        self.assertIn(SWEEP.COMPLETION_DELIVERY_HEADER, full)
        self.assertIn("HEARTING_RECEIPT_V1 " + did, full)
        self.assertIn(summary, full)
        self.assertGreater(len(full.splitlines()), 5)
        # a summary that cannot be read as one line keeps the whole delivery in full
        with mock.patch.object(JOIN, "exact_attempt_row", return_value=owner), \
                mock.patch.object(route_parent_close, "row_requested", return_value=False), \
                mock.patch.object(work_intent, "ui_translator", return_value=korean), \
                mock.patch.object(work_intent, "sealed_summary", return_value="[완료 요약] autopilot-code\n산출물: 없음"):
            self.assertIsNone(SWEEP.delivery_display_text([(self.root, [record])]))

    def test_immediately_previous_runtime_v1_body_from_real_producer_is_recognized(self):
        # The release before the short first close shipped the current headers
        # with the earlier follow-up, with and without a sealed runtime summary.
        # Build the current body with the real producer and the previous one
        # from frozen shipped bytes, never from the module's own constants.
        import dispatch_completion_join as JOIN
        import route_parent_close
        import work_intent
        from types import SimpleNamespace
        # status="done": a real row always carries it, and the receipt-wide blocker-line
        # suppression (#2324) reads it for every child before rendering.
        owner = SimpleNamespace(status="done", metadata={"dispatch_depth": "1", "worker_type": "owner",
                                          "workflow_completion": "runtime-v1"})
        summary = "[완료 요약] autopilot-code · route rt-example\n결과: 완료\n산출물: 없음"
        for case, sealed, frozen in (("no-summary", None, _FROZEN_PREVIOUS_RUNTIME_V1_FOLLOWUP),
                                     ("summary", summary,
                                      _FROZEN_PREVIOUS_RUNTIME_V1_SUMMARY_FOLLOWUP)):
            with self.subTest(case=case):
                did = "delivery-" + ("e" if sealed else "f") * 32
                self.seed_turn(delivery_id=did, receipt=_receipt(children=[{
                    "attempt_id": "att-0000000000000000000000000000bbbb", "status": "done",
                    "readiness": "ready", "reason": "completed",
                    "required_action": "advance-completed", "harness": "opencode",
                    "delivery_classification": "completion"}]))
                record = {**self._mark_sent_ambiguous(did), SWEEP.STORAGE_KEY: self.SID}
                with mock.patch.object(JOIN, "exact_attempt_row", return_value=owner), \
                        mock.patch.object(route_parent_close, "row_requested", return_value=False), \
                        mock.patch.object(work_intent, "sealed_summary", return_value=sealed):
                    followup = SWEEP._followup(self.root, record)
                    self.assertIn("Close per §0.5", followup)
                    self.assertEqual(sealed is not None, summary in followup)
                    current = SWEEP.delivery_context([(self.root, [record])])
                    self.assertEqual(current.count(followup), 1)
                    # The releases before the first line sent the text alone: every one of theirs is built from it.
                    lined, current = current, SWEEP.notice_text.under_first_line(current)
                    if sealed:          # (the row of this fixture has no title to name a work without a summary by)
                        self.assertRegex(lined.splitlines()[0], "^Hearting notice — Work done: ")
                    previous = current.replace(
                        followup, frozen + ("\n" + sealed if sealed else ""), 1)
                    self.assertNotEqual(previous, current)
                    older = previous.replace(SWEEP.COMPLETION_DELIVERY_HEADER,
                                             _FROZEN_COMPLETION_DELIVERY_HEADER, 1)
                    short_frozen = (_FROZEN_SHORT_RUNTIME_V1_SUMMARY_FOLLOWUP if sealed
                                    else _FROZEN_SHORT_RUNTIME_V1_FOLLOWUP)
                    short = current.replace(followup, short_frozen + ("\n" + sealed if sealed else ""), 1)
                    self.assertNotEqual(short, current)
                    decision_frozen = (_FROZEN_DECISION_RUNTIME_V1_SUMMARY_FOLLOWUP if sealed
                                       else _FROZEN_DECISION_RUNTIME_V1_FOLLOWUP)
                    decision = current.replace(followup, decision_frozen + ("\n" + sealed if sealed else ""), 1)
                    self.assertNotEqual(decision, current)
                    shipped_frozen = (_FROZEN_SHIPPED_RUNTIME_V1_SUMMARY_FOLLOWUP if sealed
                                      else _FROZEN_SHIPPED_RUNTIME_V1_FOLLOWUP)
                    shipped = current.replace(followup, shipped_frozen + ("\n" + sealed if sealed else ""), 1)
                    self.assertNotEqual(shipped, current)
                    # What v4.32.4 sent went out under its own completion header, for each
                    # follow-up it or the releases before it shipped.
                    under_shipped = [body.replace(SWEEP.COMPLETION_DELIVERY_HEADER,
                                                  _FROZEN_SHIPPED_COMPLETION_DELIVERY_HEADER, 1)
                                     for body in (shipped, previous, short, decision)]
                    self.assertTrue(all(_FROZEN_SHIPPED_COMPLETION_DELIVERY_HEADER in body
                                        for body in under_shipped))
                    accepted_bodies = ([lined, current, previous, short, decision, shipped, *under_shipped]
                                       + ([] if sealed else [older]))
                    for body in accepted_bodies:
                        messages = [{"info": {"sessionID": self.SID, "role": "user"},
                                     "parts": [{"type": "text", "text": body}]}]
                        accepted = SWEEP._opencode_delivery_expectations(
                            [self.root], "opencode-turn", self.SID, messages)
                        self.assertEqual([item["text"] for item in accepted], [body])
                    never_shipped = current.replace(SWEEP.COMPLETION_DELIVERY_HEADER,
                                                    _FROZEN_COMPLETION_DELIVERY_HEADER, 1)
                    for altered in (previous + " ", previous.replace("First close:", "First close :", 1),
                                    short + " ", short.replace(short_frozen, short_frozen[:-1], 1),
                                    decision + " ", decision.replace(decision_frozen, decision_frozen[:-1], 1),
                                    previous.replace(frozen, frozen[:-1], 1), never_shipped):
                        messages = [{"info": {"sessionID": self.SID, "role": "user"},
                                     "parts": [{"type": "text", "text": altered}]}]
                        self.assertEqual(SWEEP._opencode_delivery_expectations(
                            [self.root], "opencode-turn", self.SID, messages), [])

    def test_open_row_harvest_line_from_the_previous_release_is_recognized(self):
        # PG-35: the open-row line now names the shared entry point. A body the
        # previous release already queued named the Codex wrapper of the same
        # tree; build that one from frozen bytes, never from the module helper.
        import dispatch_completion_join as JOIN
        did = "delivery-" + "9" * 32
        attempt = "att-0000000000000000000000000000cccc"
        self.seed_turn(delivery_id=did, receipt=_receipt(children=[{
            "attempt_id": attempt, "status": "open", "readiness": "ready",
            "reason": "terminal-observed", "required_action": "complete-open",
            "harness": "opencode", "delivery_classification": "attention"}]))
        record = {**self._mark_sent_ambiguous(did), SWEEP.STORAGE_KEY: self.SID}
        followup = SWEEP._followup(self.root, record)
        jobs = SWEEP.record_jobs(self.root, record)
        current_line = (f"python3 {JOIN.ROOT / 'utilities' / 'dispatch-harvest.py'} --jobs "
                        f"{jobs} --attempt-id {attempt} --status open --mark-done")
        frozen_line = (f"{JOIN.ROOT / 'adapters' / 'codex' / 'bin' / 'preflight.sh'} harvest --jobs "
                       f"{jobs} --attempt-id {attempt} --status open --mark-done")
        self.assertIn(current_line, followup)
        current = SWEEP.delivery_context([(self.root, [record])])
        previous = current.replace(current_line, frozen_line, 1)
        self.assertNotEqual(previous, current)
        for body in (current, previous):
            messages = [{"info": {"sessionID": self.SID, "role": "user"},
                         "parts": [{"type": "text", "text": body}]}]
            self.assertEqual([item["text"] for item in SWEEP._opencode_delivery_expectations(
                [self.root], "opencode-turn", self.SID, messages)], [body])
        for altered in (previous + " ", previous.replace("preflight.sh harvest", "preflight.sh  harvest", 1),
                        current.replace(current_line, frozen_line.replace("/codex/", "/opencode/"), 1)):
            messages = [{"info": {"sessionID": self.SID, "role": "user"},
                         "parts": [{"type": "text", "text": altered}]}]
            self.assertEqual(SWEEP._opencode_delivery_expectations(
                [self.root], "opencode-turn", self.SID, messages), [])

    def test_previous_mixed_headers_settle_exact_native_receipts_without_resend(self):
        import session_notice
        for version, legacy in (("previous-short", False), ("legacy-long", True)):
            with self.subTest(version=version):
                suffix = "a" if legacy else "b"
                completion_id = "delivery-" + suffix * 32
                gate_id = "delivery-" + ("c" if legacy else "d") * 32
                self.seed_turn(delivery_id=completion_id)
                self.seed_turn(delivery_id=gate_id, receipt={
                    "kind": "human-gate", "route_id": "rt-example", "route_file": "/r/route.json",
                    "owner_attempt_id": "att-owner", "gate": "frame-review",
                    "artifact_path": "/art/frame-summary.md"})
                notice = session_notice.notify(
                    "opencode", self.SID, key="mixed:" + version, subject="run finished",
                    text="run=fixture", jobs=self.root / "jobs.log")
                ids = [completion_id, gate_id, notice["delivery_id"]]
                records = [{**self._mark_sent_ambiguous(did), SWEEP.STORAGE_KEY: self.SID}
                           for did in ids]
                followup = _current_runtime_v1_followup() + "\nprior next-action handle"
                with mock.patch.object(SWEEP, "_followup", return_value=followup):
                    current = SWEEP.delivery_context([(self.root, records)])
                    previous = _previous_native_body(current, legacy=legacy)
                    native = [{"info": {"sessionID": self.SID, "role": "user"},
                               "parts": [{"type": "text", "text": previous}]}]
                    self._expire_ambiguous(ids)
                    result = self.deliver_in_process(messages=native)
                    self.assertEqual(result["records"], [])
                    self.assertEqual(result["text"], "")
                    self.assertEqual(self.deliver_in_process(messages=native)["text"], "")
                for did in ids:
                    record = PD.read(self.root, self.SID, did)
                    self.assertEqual((record["state"], record["attempts"]), ("acked", 1))

    def test_prior_batch_settles_open_member_after_other_member_was_acked(self):
        first_id = "delivery-" + "a" * 32
        second_id = "delivery-" + "b" * 32
        self.seed_turn()
        self._seed(self.SID, recipient_kind="opencode-turn", delivery_id=second_id,
                   route_id="rt-second")
        first = self._mark_sent_ambiguous(first_id)
        second = self._mark_sent_ambiguous(second_id)
        prior_body = SWEEP.delivery_context([
            (self.root, [{**second, SWEEP.STORAGE_KEY: self.SID},
                         {**first, SWEEP.STORAGE_KEY: self.SID}])])
        identity = PD.received_ack_identity(second, self.SID, second_id)
        PD.ack_received(self.root, self.SID, second_id, expected_identity=identity,
                        acked_by="independent-carrier")
        prior_body = _previous_native_body(prior_body)
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": prior_body}]}]

        result = self.run_plugin(self.IDLE_THEN_WAIT, native_messages=native, quick_look=True)

        self.assertEqual(result["prompts"], [])
        self.assertEqual(PD.read(self.root, self.SID, first_id)["state"], "acked")
        self.assertEqual(PD.read(self.root, self.SID, second_id)["state"], "acked")
        self.assertEqual(PD.read(self.root, self.SID, first_id)["attempts"], 1)
        self.assertEqual(PD.read(self.root, self.SID, second_id)["attempts"], 1)

    def test_partial_prior_batch_body_is_unreceived_and_recovers_both_members(self):
        import dispatch_recipient_receipt as recipient_receipt
        first_id = "delivery-" + "a" * 32
        second_id = "delivery-" + "b" * 32
        self.seed_turn()
        self._seed(self.SID, recipient_kind="opencode-turn", delivery_id=second_id,
                   route_id="rt-second")
        first = self._mark_sent_ambiguous(first_id)
        second = self._mark_sent_ambiguous(second_id)
        prior_body = SWEEP.delivery_context([
            (self.root, [{**first, SWEEP.STORAGE_KEY: self.SID},
                         {**second, SWEEP.STORAGE_KEY: self.SID}])])
        prior_body = _previous_native_body(prior_body)
        second_marker = recipient_receipt.receipt_marker(second, self.SID)
        partial_body = prior_body[:prior_body.index(second_marker)]
        self.assertIn(recipient_receipt.receipt_marker(first, self.SID), partial_body)
        self.assertNotIn(second_marker, partial_body)
        self._expire_ambiguous((first_id, second_id))
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": partial_body}]}]

        result = self.run_plugin(self.IDLE_THEN_WAIT, native_messages=native)

        self.assertEqual(len(result["prompts"]), 1)
        sent_body = result["prompts"][0]["body"]["parts"][0]["text"]
        self.assertIn(first_id, sent_body)
        self.assertIn(second_id, sent_body)
        for delivery_id in (first_id, second_id):
            record = PD.read(self.root, self.SID, delivery_id)
            self.assertEqual(record["state"], "acked")
            self.assertEqual(record["attempts"], 2)

    def test_foreign_identity_in_prior_batch_is_unreceived_and_recovers_both_members(self):
        import dispatch_recipient_receipt as recipient_receipt
        first_id = "delivery-" + "a" * 32
        second_id = "delivery-" + "b" * 32
        self.seed_turn()
        self._seed(self.SID, recipient_kind="opencode-turn", delivery_id=second_id,
                   route_id="rt-second")
        first = self._mark_sent_ambiguous(first_id)
        second = self._mark_sent_ambiguous(second_id)
        prior_body = SWEEP.delivery_context([
            (self.root, [{**first, SWEEP.STORAGE_KEY: self.SID},
                         {**second, SWEEP.STORAGE_KEY: self.SID}])])
        prior_body = _previous_native_body(prior_body)
        genuine_marker = recipient_receipt.receipt_marker(second, self.SID)
        foreign_body = prior_body.replace(genuine_marker,
                                          genuine_marker.rsplit(" ", 1)[0] + " " + "0" * 64)
        self.assertNotEqual(foreign_body, prior_body)
        self._expire_ambiguous((first_id, second_id))
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": foreign_body}]}]

        result = self.run_plugin(self.IDLE_THEN_WAIT, native_messages=native)

        self.assertEqual(len(result["prompts"]), 1)
        sent_body = result["prompts"][0]["body"]["parts"][0]["text"]
        self.assertIn(first_id, sent_body)
        self.assertIn(second_id, sent_body)
        for delivery_id in (first_id, second_id):
            record = PD.read(self.root, self.SID, delivery_id)
            self.assertEqual(record["state"], "acked")
            self.assertEqual(record["attempts"], 2)

    def test_settle_requires_a_strictly_future_integer_claim_deadline(self):
        self.seed_turn()
        handed = self.cli("deliver")
        did = handed["records"][0]["delivery_id"]
        path = PD.record_path(self.root, self.SID, did)
        now_ns = 20000
        cases = (
            ("missing", None, False),
            ("malformed", "20000", False),
            ("boolean", True, False),
            ("expired", now_ns - 1, False),
            ("exactly-now", now_ns, False),
            ("future", now_ns + 1, True),
        )
        for name, deadline, valid in cases:
            with self.subTest(deadline=name):
                record = json.loads(path.read_text(encoding="utf-8"))
                if deadline is None:
                    record.pop("claim_deadline_ns", None)
                else:
                    record["claim_deadline_ns"] = deadline
                record["claimed_at_ns"] = now_ns - 2  # on the clock `settle_at` reads
                path.write_text(json.dumps(record), encoding="utf-8")
                result = self.settle_at(handed, now_ns)
                if valid:
                    self.assertEqual(result["records"][0]["delivery_id"], did)
                    self.assertEqual(result["text"], handed["text"])
                else:
                    self.assertEqual(result["text"], "")
                    self.assertEqual(result["records"], [])

    def test_settle_with_replaced_identity_returns_no_stale_context(self):
        self.seed_turn()
        handed = self.cli("deliver")
        did = handed["records"][0]["delivery_id"]
        path = PD.record_path(self.root, self.SID, did)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["route_node"] = "replacement-node"
        path.write_text(json.dumps(raw), encoding="utf-8")
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": handed["text"]}]}]
        result = self.cli("settle", json.dumps({**handed, "messages": native}))
        self.assertEqual(result["text"], "")
        self.assertEqual(result["records"], [])
        self.assertEqual(result["unknown_ids"], [did])
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "claimed")

    def test_settle_record_io_failure_returns_no_raw_fallback(self):
        self.seed_turn()
        handed = self.cli("deliver")
        did = handed["records"][0]["delivery_id"]
        output = io.StringIO()
        payload = {**handed, "messages": []}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(SWEEP.pending_delivery, "read", side_effect=OSError("read failed")), \
             contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main([
                "settle", "--recipient-kind", "opencode-turn", "--session", self.SID,
            ]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["text"], "")
        self.assertEqual(result["records"], [])
        self.assertEqual(result["unknown_ids"], [did])
        self.assertEqual(PD.read(self.root, self.SID, did)["state"], "claimed")

    def test_quoted_marker_does_not_ack_or_hide_the_turn_fallback(self):
        import dispatch_recipient_receipt as recipient_receipt
        self.seed_turn()
        did = "delivery-" + "a" * 32
        PD.claim(self.root, self.SID, did, claim_owner="other-carrier", lease_seconds=30,
                 require_generation_proof=False)
        PD.mark_sent_ambiguous(self.root, self.SID, did, claim_owner="other-carrier")
        current = PD.read(self.root, self.SID, did)
        PD.reclaim(self.root, self.SID, did, now_ns=current["claim_deadline_ns"] + 1)
        marker = recipient_receipt.receipt_marker(PD.read(self.root, self.SID, did), self.SID)
        quoted = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": "Quoted marker: " + marker}]}]
        result = self.run_plugin(self.IDLE_THEN_WAIT, native_messages=quoted)
        self.assertEqual(len(result["prompts"]), 1)
        self.assertIn(marker, result["prompts"][0]["body"]["parts"][0]["text"])
        self.assertEqual(self.state(), "acked")
        self.assertEqual(PD.read(self.root, self.SID, did)["attempts"], 2)

    def test_mixed_batch_settles_only_the_unchanged_identity(self):
        self.seed_turn()
        second_id = "delivery-" + "b" * 32
        self._seed(self.SID, recipient_kind="opencode-turn", delivery_id=second_id,
                   route_id="rt-second")
        handed = self.cli("deliver")
        self.assertEqual(len(handed["records"]), 2)
        changed_id = next(item["delivery_id"] for item in handed["records"]
                          if item["delivery_id"] == second_id)
        path = PD.record_path(self.root, self.SID, changed_id)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["route_node"] = "replacement-node"
        path.write_text(json.dumps(raw), encoding="utf-8")
        native = [{"info": {"sessionID": self.SID, "role": "user"},
                   "parts": [{"type": "text", "text": handed["text"]}]}]
        result = self.cli("settle", json.dumps({**handed, "messages": native}))
        original_id = next(item["delivery_id"] for item in handed["records"]
                           if item["delivery_id"] != changed_id)
        self.assertEqual(result["received_ids"], [original_id])
        self.assertEqual(result["unknown_ids"], [changed_id])
        self.assertEqual(result["text"], "")
        self.assertEqual(result["records"], [])
        self.assertEqual(PD.read(self.root, self.SID, original_id)["state"], "acked")
        self.assertEqual(PD.read(self.root, self.SID, changed_id)["state"], "claimed")

    def test_restored_session_creation_reconnects_then_idle_starts_one_turn(self):
        self.seed_turn()
        result = self.run_plugin('''
await hooks.event({event: {type: "session.created", properties: {info: {id: "ses-oc-parent"}}}});
if (prompts.length) throw new Error("activation itself started a turn");
await hooks.event({event: {type: "session.idle", properties: {sessionID: "ses-oc-parent"}}});
// The delivery chain spawns Python children; wait for its settle record, not a fixed 1.5 s.
for (let i = 0; i < 200 && !logs.some(row => row.extra?.stage === "settle"); i++)
  await new Promise(r => setTimeout(r, 50));
''')
        self.assertEqual(len(result["prompts"]), 1)
        self.assertEqual(result["prompts"][0]["path"], {"id": self.SID})
        self.assertEqual(self.state(), "acked")

    def test_existing_selected_session_restores_without_a_creation_event(self):
        self.seed_turn()
        result = self.run_plugin('''
if (prompts.length) throw new Error("startup context was treated as receipt");
await hooks.event({event: {type: "session.idle", properties: {sessionID: "ses-oc-parent"}}});
// The delivery chain spawns Python children; wait for its settle record, not a fixed 1.5 s.
for (let i = 0; i < 200 && !logs.some(row => row.extra?.stage === "settle"); i++)
  await new Promise(r => setTimeout(r, 50));
''', restored_selector=True)
        self.assertEqual(len(result["prompts"]), 1)
        self.assertEqual(result["prompts"][0]["path"], {"id": self.SID})
        self.assertEqual(self.state(), "acked")

    def test_actual_open_code_activation_detaches_slow_recovery_until_delivery_ack(self):
        self.seed_turn()
        record_path = PD.record_path(self.root, self.SID, "delivery-" + "a" * 32)
        snapshot = self.root.parent / "opencode-activation-complete.txt"
        barrier = _SlowRecoveryBarrier(self.root.parent / "oc-recovery.sock")
        requests = self.root.parent / "common-recovery-requests.jsonl"
        bodies = self.root.parent / "slow-recovery-bodies.jsonl"
        try:
            probe_env, requests, bodies = _slow_recovery_probe(
                self.root.parent, record_path, snapshot, barrier=barrier)
            result = self.run_plugin(f'''writeFileSync(process.env.R1_SNAPSHOT_PATH, "activation-complete\\n");
await hooks.event({{event: {{type: "session.idle", properties: {{sessionID: "{self.SID}"}}}}}});
for (let i = 0; i < 200; i++) {{
  if (logs.some(row => row.service === "hearting-completion-carrier"
      && row.extra?.stage === "settle" && row.extra?.reason === "native-receipt")) break;
  await new Promise(r => setTimeout(r, 50));
}}
''', restored_selector=True, extra_env=probe_env)
            self.assertEqual(len(result["prompts"]), 1)
            self.assertIn("att-0000000000000000000000000000bbbb",
                          result["prompts"][0]["body"]["parts"][0]["text"])
            self.assertTrue(barrier.wait_until_entered(5), barrier.error or "recovery body did not enter barrier")
            self.assertTrue(barrier.is_held, "recovery body entered but was not held")
            self.assertFalse(bodies.exists(), "recovery body sampled state before barrier release")
            self.assertEqual(snapshot.read_text(encoding="utf-8"), "activation-complete\n")
            self.assertEqual(self.state(), "acked")
        finally:
            _finish_slow_recovery_probe(self, barrier, requests, bodies)
        self.assertTrue(barrier.join(), "recovery barrier server did not stop after release")
        request_rows = _read_jsonl_after(self, requests)
        self.assertEqual(len(request_rows), 1, request_rows)
        self.assertTrue(request_rows[0]["start_new_session"])
        self.assertEqual(Path(request_rows[0]["argv"][1]), ROOT / "utilities/peer-steward.py")
        body_rows = _read_jsonl_after(self, bodies)
        self.assertEqual(body_rows[0]["state"], "acked")
        self.assertEqual(body_rows[0]["snapshot"], "activation-complete\n")
        self.assertIsNone(body_rows[0]["barrier_error"])

    def test_actual_open_code_empty_activation_requests_recovery_without_roots_or_jobs(self):
        for case, root_exists, seed_record in (
            ("missing-root", False, False),
            ("missing-jobs", True, True),
        ):
            with self.subTest(case=case):
                case_base = self.root.parent / f"opencode-{case}"
                dispatch_root = case_base / "dispatch"
                if root_exists:
                    dispatch_root.mkdir(parents=True)
                delivery_id = "delivery-" + "a" * 32
                if seed_record:
                    previous_root = self.root
                    self.root = dispatch_root
                    try:
                        self.seed_turn()
                    finally:
                        self.root = previous_root
                    (dispatch_root / "jobs.log").unlink()

                record_path = PD.record_path(dispatch_root, self.SID, delivery_id)
                snapshot = case_base / "activation-complete.txt"
                probe_env, requests, bodies = _slow_recovery_probe(case_base, record_path, snapshot)
                extra_env = {
                    **probe_env,
                    "AGENT_HOME": str(ROOT),
                    "AGENT_DISPATCH_JOBS": str(dispatch_root / "jobs.log"),
                    "HARNESS_STATE_ROOT": str(case_base / "stable-state"),
                    "AGENT_PEER_LEDGER_ROOT": str(case_base / "peer-ledger"),
                }
                result = self.run_plugin(
                    'writeFileSync(process.env.R1_SNAPSHOT_PATH, "activation-complete\\n");',
                    restored_selector=True, extra_env=extra_env,
                )
                self.assertEqual(result["prompts"], [])
                carrier = [item["extra"] for item in result["logs"]
                           if item.get("service") == "hearting-completion-carrier"]
                self.assertFalse(any(item["stage"] in {"claim", "settle"} for item in carrier))
                request_rows = _read_jsonl_after(self, requests)
                self.assertEqual(len(request_rows), 1, request_rows)
                self.assertTrue(request_rows[0]["start_new_session"])
                self.assertEqual(Path(request_rows[0]["argv"][1]), ROOT / "utilities/peer-steward.py")
                body_rows = _read_jsonl_after(self, bodies)
                self.assertEqual(body_rows[0]["snapshot"], "activation-complete\n")
                if seed_record:
                    self.assertEqual(PD.read(dispatch_root, self.SID, delivery_id)["state"], "pending")

    def test_a_turn_opencode_did_not_take_is_released_for_the_next_pass(self):
        self.seed_turn()
        result = self.run_plugin(self.IDLE_THEN_WAIT, prompt_async="refuse")
        self.assertEqual(len(result["prompts"]), 1)
        self.assertEqual(self.state(), "pending")
        self.assertIn("not-accepted", [item["extra"]["reason"] for item in result["logs"]
                                       if item["service"] == "hearting-completion-carrier"])

    def test_timeout_with_exact_native_user_message_settles_without_resend(self):
        self.seed_turn()
        result = self.run_plugin(self.IDLE_THEN_WAIT, prompt_async="timeout-native")
        self.assertEqual(len(result["prompts"]), 1)
        self.assertEqual(self.state(), "acked")
        carrier = [item["extra"] for item in result["logs"]
                   if item["service"] == "hearting-completion-carrier"]
        self.assertIn(("prompt", "timeout"), [(item["stage"], item["reason"]) for item in carrier])
        self.assertIn(("settle", "native-receipt"), [(item["stage"], item["reason"]) for item in carrier])

    def test_timeout_without_native_user_message_holds_the_sent_claim(self):
        # A prompt that timed out unanswered may still persist: it is held, not
        # released, so the next idle pass settles it from history instead of
        # opening another turn (PR #1436 review P2-1: 11 turns in 120 s before).
        self.seed_turn()
        result = self.run_plugin(self.IDLE_THEN_WAIT, prompt_async="timeout-absent")
        self.assertEqual(len(result["prompts"]), 1)
        self.assertEqual(self.state(), "claimed")
        carrier = [item["extra"] for item in result["logs"]
                   if item["service"] == "hearting-completion-carrier"]
        self.assertIn(("settle", "sent-unobserved-held"),
                      [(item["stage"], item["reason"]) for item in carrier])

    def test_a_pruned_import_root_keeps_the_exact_registry_and_wakes_the_parent(self):
        for cached_roots in (False, True):
            with self.subTest(cached_roots=cached_roots):
                # Import the plugin as a managed release, then retire that release
                # while the parent is idle. The current release and registry stay live.
                frozen = self.root.parent / ("imported-warm" if cached_roots else "imported-cold")
                plugin = frozen / "adapters/opencode/plugins/hearting-guards.js"
                plugin.parent.mkdir(parents=True)
                shutil.copyfile(ROOT / "adapters/opencode/plugins/hearting-guards.js", plugin)
                (frozen / "package.json").write_text('{"type":"module"}')
                for folder in ("core", "utilities", "tools", "hooks"):
                    (frozen / folder).symlink_to(ROOT / folder, target_is_directory=True)
                (frozen / "adapters/opencode/bin").symlink_to(ROOT / "adapters/opencode/bin", target_is_directory=True)
                data_home = frozen.parent / (frozen.name + "-data")
                current = data_home / "hearting/current"
                current.parent.mkdir(parents=True)
                current.symlink_to(ROOT, target_is_directory=True)
                env = self.env()
                env.update(AGENT_HOME=str(frozen), XDG_DATA_HOME=str(data_home))
                script = r'''
import { pathToFileURL } from "node:url";
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.AGENT_HOME + "/adapters/opencode/plugins/hearting-guards.js"));
const prompts = [], logs = [], nativeMessages = [];
process.env.HERDR_PANE_ID = "";
const session = {messages: async () => ({data: nativeMessages}), promptAsync: async (request) => {
  prompts.push(request);
  nativeMessages.push({info: {sessionID: "ses-oc-parent", role: "user"}, parts: request.body.parts});
  return {response: {ok: true, status: 204}};
}};
const hooks = await AgentHarnessGuards({client: {app: {log: async (entry) => {logs.push(entry.body)}}, session}, directory: process.cwd()});
await hooks["shell.env"]({sessionID: "ses-oc-parent"}, {env: {}});
await hooks.event({event: {type: "session.idle", properties: {sessionID: "ses-oc-parent"}}});
const rootsKnown = () => logs.some(row => row.extra?.stage === "roots" && row.extra?.reason === "resolved");
if (WARM) {
  for (let i = 0; i < 300 && !rootsKnown(); i++) await new Promise(r => setTimeout(r, 50));
  await new Promise(r => setTimeout(r, 1000));
}
console.log("ready");
for (let i = 0; i < 200 && !prompts.length; i++) await new Promise(r => setTimeout(r, 100));
await new Promise(r => setTimeout(r, 1000));
hooks.dispose();
console.log(JSON.stringify({prompts, logs}));
'''.replace("WARM", json.dumps(cached_roots))
                node = subprocess.Popen([self.native_node(), "--input-type=module", "-e",
                                         self.admitted_plugin_script(script, quick_look=True)],
                                        env=env, cwd=self.root, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
                try:
                    self.assertEqual(node.stdout.readline().strip(), "ready")
                    frozen.rename(frozen.with_name(frozen.name + "-retired"))
                    self.seed_turn()
                    out, err = node.communicate(timeout=40)
                finally:
                    if node.poll() is None:
                        node.kill()
                self.assertEqual(node.returncode, 0, err)
                result = json.loads(out.strip().splitlines()[-1])
                self.assertEqual(len(result["prompts"]), 1)
                self.assertEqual(result["prompts"][0]["path"], {"id": self.SID})
                self.assertEqual(self.state(), "acked")
                fallbacks = [item["extra"] for item in result["logs"]
                             if item["service"] == "hearting-completion-carrier"
                             and item["extra"]["reason"] == "root-fallback"]
                self.assertIn("deliver", [item["action"] for item in fallbacks])
                self.assertIn("settle", [item["action"] for item in fallbacks])
                self.assertTrue(all(item["sessionID"] == self.SID for item in fallbacks))
                self.assertTrue(all(item["root"] == str(current) for item in fallbacks))
                shutil.rmtree(PD.record_directory(self.root, self.SID))

    def test_a_record_written_after_the_parent_went_idle_arrives_by_the_interval_look(self):
        # The usual order: the parent yields first, the owner finishes later. Only the
        # plugin's own interval look (no event from the idle session) can deliver it.
        js = r'''
import { pathToFileURL } from "node:url";
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.AGENT_HOME + "/adapters/opencode/plugins/hearting-guards.js"));
const prompts = [], nativeMessages = [];
const session = {messages: async () => ({data: nativeMessages}), prompt: async () => ({data: null}),
  promptAsync: async (request) => {
    prompts.push(request);
    nativeMessages.push({info: {sessionID: "ses-oc-parent", role: "user"}, parts: request.body.parts});
    return {response: {ok: true, status: 204}};
  }};
process.env.HERDR_PANE_ID = "";
const hooks = await AgentHarnessGuards({client: {app: {log: async () => {}}, session}, directory: process.cwd()});
await hooks["shell.env"]({sessionID: "ses-oc-parent"}, {env: {}});
await hooks.event({event: {type: "session.idle", properties: {sessionID: "ses-oc-parent"}}});
console.log("idle");
for (let i = 0; i < 300 && !prompts.length; i++) await new Promise(r => setTimeout(r, 100));
await new Promise(r => setTimeout(r, 1500));
hooks.dispose();
console.log(JSON.stringify({prompts}));
process.exit(0);
'''
        self.env()
        node = subprocess.Popen([self.native_node(), "--input-type=module", "-e",
                                 self.admitted_plugin_script(js, quick_look=True)],
                                env=self.env(), cwd=str(self.root),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(node.stdout.readline().strip(), "idle")
            self.seed_turn()                                    # the owner finishes now
            out, err = node.communicate(timeout=60)
        finally:
            if node.poll() is None:
                node.kill()
        self.assertEqual(node.returncode, 0, err)
        prompts = json.loads(out.strip().splitlines()[-1])["prompts"]
        self.assertEqual(len(prompts), 1)
        self.assertIn("att-0000000000000000000000000000bbbb", prompts[0]["body"]["parts"][0]["text"])
        self.assertEqual(self.state(), "acked")

    def test_the_carrier_names_itself_only_where_it_can_carry(self):
        script = r'''
const out = {env: {}};
await hooks["shell.env"]({sessionID: "ses-oc-parent"}, out);
console.log(JSON.stringify({carrierEnv: out.env.AGENT_PARENT_COMPLETION_CARRIER}));
'''
        for mode, expected in (("accept", "opencode-turn:ses-oc-parent"), ("absent", "")):
            with self.subTest(mode=mode):
                js_env = self.run_plugin_env(script, mode)
                self.assertEqual(js_env, expected)

    def test_deliver_helper_gets_30s_while_other_actions_keep_10s_and_ticks_cannot_overlap(self):
        # The deliver action runs the whole sweep entry (expectations plus the
        # budgeted claim pass), measured at 6.4-9.2 s on an unloaded machine and
        # past the old flat 10 s bound whenever the host is loaded (stage-1
        # measurement, 2026-12-11). Only deliver gets 30 s; every other carrier
        # action keeps its 10 s bound. The longer bound cannot stack helper
        # calls for one session: the interval tick (5 s), the idle callback and
        # the in-turn leg all enter through the one `busy` set, which deliver()
        # checks and then claims with no await in between, and releases only in
        # its finally after the helper promise settles -- so a tick that fires
        # while a deliver is in flight logs delivery-in-flight and spawns
        # nothing. No second in-flight marker is needed.
        source = (ROOT / "adapters/opencode/plugins/hearting-guards.js").read_text(encoding="utf-8")
        carrier = source[source.index("function carrierCommand"):
                         source.index("function createCompletionCarrier")]
        self.assertRegex(carrier, r'action === "deliver" \? 30000 : 10000')
        self.assertIn("timeout: timeoutMs", carrier)
        self.assertIn("}, timeoutMs)", carrier)
        deliver = source[source.index("async function deliver(sid"):]
        deliver = deliver[:deliver.index("    return {")]
        self.assertLess(deliver.index("busy.has(sid)"), deliver.index("busy.add(sid)"))
        self.assertLess(deliver.index("busy.add(sid)"), deliver.index('command("deliver"'))
        self.assertLess(deliver.index('command("deliver"'), deliver.index("busy.delete(sid)"))
        self.assertIn("deliver(id)", source[source.index("setInterval("):])

    def run_plugin_env(self, script, mode):
        js = r'''
import { pathToFileURL } from "node:url";
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.AGENT_HOME + "/adapters/opencode/plugins/hearting-guards.js"));
const session = {promptAsync: async () => ({response: {ok: true}})};
if (MODE === "absent") delete session.promptAsync;
process.env.HERDR_PANE_ID = "";
const hooks = await AgentHarnessGuards({client: {app: {log: async () => {}}, session}, directory: process.cwd()});
BODY
hooks.dispose();
'''.replace("MODE", json.dumps(mode)).replace("BODY", script)
        run = subprocess.run(["node", "--input-type=module", "-e", js], env=self.env(), cwd=str(self.root),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout.strip().splitlines()[-1])["carrierEnv"]


class OpenCodeLivenessSideChannelTest(IsolatedRootMixin, unittest.TestCase):
    """A dispatched OpenCode worker's plugin-load marker and heartbeat land where
    dispatch-liveness.py reads them, never inside the release that is AGENT_HOME."""

    def test_marker_and_heartbeat_land_beside_the_registry_not_in_the_release(self):
        # Under AGENT_HOME the reader never sees them, and the release grows a
        # .dispatch tree that the session sweep then logs into on every prompt,
        # so the superseded release refuses pruning (delta-digest-mismatch).
        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        jobs.touch()
        release = self.root.parent / "release"
        plugin = release / "adapters/opencode/plugins/hearting-guards.js"
        plugin.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "adapters/opencode/plugins/hearting-guards.js", plugin)
        (release / "package.json").write_text('{"type":"module"}')
        for folder in ("core", "utilities", "tools", "hooks"):
            (release / folder).symlink_to(ROOT / folder, target_is_directory=True)
        (release / "adapters/opencode/bin").symlink_to(ROOT / "adapters/opencode/bin", target_is_directory=True)
        env = dict(os.environ)
        env.update(AGENT_HOME=str(release), AGENT_DISPATCH_JOBS=str(jobs), HARNESS_STATE_ROOT=str(self.root),
                   OPENCODE_DISPATCH_SLUG="oc-worker", AGENT_SESSION_ROLE="worker")
        script = r'''
import { pathToFileURL } from "node:url";
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.AGENT_HOME + "/adapters/opencode/plugins/hearting-guards.js"));
process.env.HERDR_PANE_ID = "";
const hooks = await AgentHarnessGuards({client: {app: {log: async () => {}}, session: {}}, directory: process.cwd()});
await hooks.event({event: {type: "session.idle", properties: {sessionID: "ses-oc-worker"}}});
hooks.dispose();
process.exit(0);
'''
        run = subprocess.run(["node", "--input-type=module", "-e", script], env=env, cwd=str(self.root),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse((release / ".dispatch").exists())
        self.assertTrue((self.root / "plugin-load.oc-worker.mark").is_file())
        self.assertTrue((self.root / "logs" / "oc-worker.heartbeat").is_file())
        liveness = _load("opencode_dispatch_liveness", ROOT / "adapters/opencode/bin/dispatch-liveness.py")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs)}):
            self.assertTrue(liveness.plugin_loaded_for_slug(release, "oc-worker"))
            self.assertIsNotNone(liveness.heartbeat_age_min(release, "oc-worker", time.time()))


class ActivationDispatchReconcileTest(IsolatedRootMixin, unittest.TestCase):
    def test_only_canonical_session_activation_runs_existing_reconcile_owners(self):
        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        jobs.touch()
        secondary = self.root.parent / "secondary-dispatch"
        secondary.mkdir()
        with mock.patch("dispatch_contract.resolve_agent_home", return_value=self.root.parent), \
             split_patch("dispatch_contract.dispatch_state_roots", return_value=(self.root, secondary)), \
             mock.patch.object(SWEEP, "addressed_records", return_value=([], 0)), \
             mock.patch("dispatch_completion_join.reconcile_pending_delivery") as reconcile, \
             mock.patch("dispatch_batch_obligations.ensure_observers") as ensure, \
             mock.patch("peer_obligations.request_obligation_recovery", return_value=True) as request:
            SWEEP.activate(self.root, "claude-parent-runtime", "sid-activation")
            SWEEP.activate(secondary, "claude-parent-runtime", "sid-activation")
        reconcile.assert_not_called()
        ensure.assert_not_called()
        request.assert_called_once_with(lifecycle_root=self.root.parent)

    def test_canonical_activation_without_jobs_does_not_request_recovery(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with mock.patch("dispatch_contract.resolve_agent_home", return_value=self.root.parent), \
             split_patch("dispatch_contract.dispatch_state_roots", return_value=(self.root,)), \
             mock.patch.object(SWEEP, "addressed_records", return_value=([], 0)), \
             mock.patch("peer_obligations.request_obligation_recovery") as request:
            SWEEP.activate(self.root, "claude-parent-runtime", "sid-no-jobs")
        request.assert_not_called()
        peer_obligations.ensure_normal_runner.assert_not_called()

    def test_cli_activation_requests_once_after_flushed_empty_output_without_roots(self):
        class FlushOutput(io.StringIO):
            flushed = False

            def flush(self):
                self.flushed = True
                super().flush()

        output = FlushOutput()
        observed = []
        with mock.patch.object(SWEEP, "_state_roots", return_value=[]), \
             mock.patch.object(SWEEP, "request_obligation_reconciliation",
                               side_effect=lambda *, lifecycle_root=None:
                               observed.append((output.flushed, lifecycle_root))), \
             mock.patch.object(sys, "stdout", output):
            self.assertEqual(SWEEP.main(["activate", "--recipient-kind", "opencode-turn",
                                         "--session", "sid-empty"]), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload, {"text": "", "records": []})
        self.assertEqual(observed, [(True, ROOT)])

    def test_canonical_activation_continues_past_unreadable_registry(self):
        self.root.mkdir(parents=True, exist_ok=True)
        jobs = self.root / "jobs.log"
        jobs.touch()
        args = SimpleNamespace(
            jobs=jobs, sealed_batch_id="batch-activation", parent_attempt_id="att-parent",
            parent_session_id=None, attempt_id=["att-sidecar"],
            delivery_parent_id="att-parent", control_socket=self.root / "control.sock",
            queue_socket=None, thread_id=None, interval=0.1, timeout=1.0,
        )
        duty_id, _record = OBLIGATIONS.create(args)
        unreadable = b"\xffactivation-registry\n"
        jobs.write_bytes(unreadable)

        secondary = self.root.parent / "secondary-dispatch"
        secondary.mkdir()
        other_jobs = secondary / "jobs.log"
        metadata = ",".join((
            "attempt_schema_version=2", "dispatch_depth=1", "worker_type=owner",
            "launch_started=1", "supervisor_lease=flock-v1",
            "supervisor_lease_file=/fixture/owner.lease", "log_file=/fixture/owner.log",
            "attempt_id=att-activation-owner", "workflow_completion=runtime-v1",
            "note=completed-supervisor",
        ))
        other_jobs.write_text(
            f"2026-10-18T00:00:00Z\tdone\t/repo\t/wt\towner\t{metadata}\n",
            encoding="utf-8")
        other_before = other_jobs.read_bytes()
        other_args = SimpleNamespace(**vars(args))
        other_args.jobs = other_jobs
        other_args.sealed_batch_id = "batch-secondary-activation"
        other_args.attempt_id = ["att-secondary-sidecar"]
        other_args.control_socket = secondary / "control.sock"
        other_duty_id, _other_record = OBLIGATIONS.create(other_args)

        with mock.patch("dispatch_contract.resolve_agent_home", return_value=self.root.parent), \
             split_patch("dispatch_contract.dispatch_state_roots", return_value=(self.root, secondary)), \
             mock.patch.object(SWEEP, "addressed_records", return_value=([], 0)), \
             mock.patch("dispatch_completion_join.reconcile_pending_delivery") as reconcile, \
             mock.patch("dispatch_completion_join.materialize_after_terminal_close") as settle, \
             mock.patch("peer_obligations.request_obligation_recovery", return_value=True) as request:
            self.assertEqual(SWEEP.activate(self.root, "claude-parent-runtime", "sid-activation"), [])

        reconcile.assert_not_called()
        request.assert_called_once_with(lifecycle_root=self.root.parent)
        settle.assert_not_called()
        self.assertEqual(OBLIGATIONS.read(jobs, duty_id)["state"], "observing")
        self.assertEqual(OBLIGATIONS.read(other_jobs, other_duty_id)["state"], "observing")
        self.assertEqual(jobs.read_bytes(), unreadable)
        self.assertEqual(other_jobs.read_bytes(), other_before)


class AdapterRecoveryRequestTest(IsolatedRootMixin, unittest.TestCase):
    def test_codex_sessionstart_keeps_recovery_owner_when_lifecycle_record_raises(self):
        bridge = _load("codex_sessionstart_root_error_test",
                       ROOT / "adapters/codex/hooks/sessionstart-lifecycle.py")
        import dispatch_contract

        output = io.StringIO()
        with mock.patch.object(bridge, "load_payload", return_value={"session_id": "codex-root-error"}), \
             mock.patch.object(bridge, "is_worker_session", return_value=False), \
             mock.patch("session_tidy.run_hook", side_effect=RuntimeError("lifecycle unavailable")), \
             mock.patch.object(dispatch_contract, "resolve_agent_home", return_value=ROOT), \
             patch_split(dispatch_contract, "dispatch_state_roots",
                               side_effect=RuntimeError("state roots unavailable")), \
             mock.patch.object(bridge, "request_lifecycle_recovery") as request, \
             mock.patch.dict(sys.modules, {
                 "herdr_session_projection": SimpleNamespace(project=lambda *args, **kwargs: None),
             }), contextlib.redirect_stdout(output):
            self.assertEqual(bridge.main(), 0)
        request.assert_called_once_with()
        self.assertEqual(output.getvalue(), "")

    def test_codex_worker_prompt_and_sessionstart_request_recovery_without_main_context(self):
        prompt = _load("codex_userprompt_recovery_test",
                       ROOT / "adapters/codex/hooks/userprompt-lifecycle.py")
        sessionstart = _load("codex_sessionstart_recovery_test",
                             ROOT / "adapters/codex/hooks/sessionstart-lifecycle.py")
        worker_env = {
            "AGENT_SESSION_ROLE": "worker",
            "AGENT_DISPATCH_CHILD": "1",
            "AGENT_DISPATCH_DEPTH": "2",
        }
        with mock.patch.dict(os.environ, worker_env), \
             mock.patch.object(peer_obligations, "request_obligation_recovery") as request, \
             mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "codex-worker"}))), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(prompt.main(), 0)
        request.assert_called_once_with(lifecycle_root=ROOT)
        self.assertEqual(output.getvalue(), "")

        request.reset_mock()
        with mock.patch.dict(os.environ, worker_env), \
             mock.patch.object(peer_obligations, "request_obligation_recovery") as request_start, \
             mock.patch.object(sessionstart, "run_preflight", side_effect=AssertionError("main memory path")), \
             mock.patch("session_tidy.run_hook") as record_start, \
             mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "codex-worker"}))), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sessionstart.main(), 0)
        request_start.assert_called_once_with(lifecycle_root=ROOT)
        record_start.assert_not_called()
        self.assertEqual(output.getvalue(), "")

    def test_claude_sessionstart_requests_recovery_before_missing_root_return(self):
        with mock.patch.object(HOOK, "request_obligation_reconciliation") as request, \
             mock.patch.object(HOOK, "resolve_agent_home", side_effect=RuntimeError("no projection")), \
             mock.patch("sys.stdin", io.StringIO(json.dumps({
                 "session_id": "claude-session", "hook_event_name": "SessionStart",
             }))):
            self.assertEqual(HOOK.main(), 0)
        request.assert_called_once_with(lifecycle_root=ROOT)

    def test_actual_codex_sessionstart_defers_context_and_recovers_without_ack(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs.log").touch()
        delivery_id = "delivery-" + "d" * 32
        SweepTest._seed(self, recipient_kind="codex-native-queue", delivery_id=delivery_id)
        record_path = PD.record_path(self.root, "sess-owner", delivery_id)
        snapshot = self.root.parent / "codex-sessionstart-output.json"
        probe_env, requests, bodies = _slow_recovery_probe(self.root.parent, record_path, snapshot)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_", "CLAUDE_", "CODEX_", "OPENCODE_", "HERDR_", "FLEET_"))}
        env.update(self._env_patch)
        env.update(probe_env)
        result = subprocess.run(
            [sys.executable, str(ROOT / "adapters/codex/hooks/sessionstart-lifecycle.py")],
            input=json.dumps({"session_id": "sess-owner", "source": "startup"}),
            capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(PD.read(self.root, "sess-owner", delivery_id)["state"], "pending")
        snapshot.write_text(result.stdout, encoding="utf-8")
        request_rows = _read_jsonl_after(self, requests)
        self.assertEqual(len(request_rows), 1, request_rows)
        self.assertTrue(request_rows[0]["start_new_session"])
        self.assertIn("--lifecycle-root", request_rows[0]["argv"])
        self.assertEqual(request_rows[0]["argv"][-1], str(ROOT.resolve()))
        body_rows = _read_jsonl_after(self, bodies)
        self.assertEqual(body_rows[0]["state"], "pending")
        self.assertEqual(body_rows[0]["snapshot"], result.stdout)

    def test_actual_codex_sessionstart_requests_once_without_context_root_jobs_or_sid(self):
        for case, sid, root_exists, seed_record in (
            ("missing-root", "codex-no-root", False, False),
            ("missing-jobs", "codex-no-jobs", True, True),
            ("missing-sid", "", False, False),
        ):
            with self.subTest(case=case):
                case_base = self.root.parent / f"codex-{case}"
                dispatch_root = case_base / "dispatch"
                if root_exists:
                    dispatch_root.mkdir(parents=True)
                delivery_id = "delivery-" + "b" * 32
                if seed_record:
                    previous_root = self.root
                    self.root = dispatch_root
                    try:
                        SweepTest._seed(self, session_id=sid, recipient_kind="codex-native-queue",
                                        delivery_id=delivery_id)
                    finally:
                        self.root = previous_root
                    (dispatch_root / "jobs.log").unlink()

                record_path = PD.record_path(dispatch_root, sid or "missing-sid", delivery_id)
                snapshot = case_base / "sessionstart-output.json"
                probe_env, requests, bodies = _slow_recovery_probe(case_base, record_path, snapshot)
                env = {key: value for key, value in os.environ.items()
                       if not key.startswith(("AGENT_", "CLAUDE_", "CODEX_", "OPENCODE_", "HERDR_", "FLEET_"))}
                env.update(self._env_patch)
                env.update(probe_env)
                env.update({
                    "AGENT_HOME": str(ROOT),
                    "AGENT_DISPATCH_JOBS": str(dispatch_root / "jobs.log"),
                    "HARNESS_STATE_ROOT": str(case_base / "stable-state"),
                    "AGENT_PEER_LEDGER_ROOT": str(case_base / "peer-ledger"),
                })
                payload = {"source": "startup", "cwd": str(self.root.parent)}
                if sid:
                    payload["session_id"] = sid
                result = subprocess.run(
                    [sys.executable, str(ROOT / "adapters/codex/hooks/sessionstart-lifecycle.py")],
                    input=json.dumps(payload), capture_output=True, text=True,
                    env=env, cwd=str(ROOT), timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                snapshot.write_text(result.stdout, encoding="utf-8")
                request_rows = _read_jsonl_after(self, requests)
                self.assertEqual(len(request_rows), 1, request_rows)
                self.assertTrue(request_rows[0]["start_new_session"])
                self.assertEqual(request_rows[0]["argv"][-1], str(ROOT.resolve()))
                body_rows = _read_jsonl_after(self, bodies)
                self.assertEqual(body_rows[0]["snapshot"], result.stdout)
                if seed_record:
                    self.assertEqual(PD.read(dispatch_root, sid, delivery_id)["state"], "pending")

    def test_opencode_worker_init_and_session_created_use_shared_recovery_entry(self):
        capture = self.root.parent / "opencode-recovery-calls.tsv"
        bin_dir = self.root.parent / "fixture-bin"
        bin_dir.mkdir()
        fake_python = bin_dir / "python3"
        fake_python.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do if [ \"$arg\" = '__ensure-obligations' ]; then\n"
            "printf '%s\\t%s\\t%s\\t%s\\t%s\\t' \"$AGENT_DISPATCH_JOBS\" \"$HARNESS_STATE_ROOT\" \"$AGENT_PEER_LEDGER_ROOT\" \"$XDG_STATE_HOME\" \"$AGENT_HOME\" >> \"$RECOVERY_CAPTURE\"\n"
            "for item in \"$@\"; do printf '%s ' \"$item\" >> \"$RECOVERY_CAPTURE\"; done\n"
            "printf '\\n' >> \"$RECOVERY_CAPTURE\"; fi; done\n",
            encoding="utf-8",
        )
        fake_python.chmod(0o755)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "jobs.log").touch()
        env = os.environ.copy()
        env.pop("AGENT_DISPATCH_REGISTERED_WORKER", None)
        env.update({
            "AGENT_SESSION_ROLE": "worker",
            "AGENT_DISPATCH_CHILD": "1",
            "AGENT_DISPATCH_DEPTH": "2",
            "AGENT_DISPATCH_JOBS": str(self.root / "jobs.log"),
            "HARNESS_STATE_ROOT": str(self.root.parent / "harness-state"),
            "AGENT_PEER_LEDGER_ROOT": str(self.root.parent / "peer-ledger"),
            "XDG_STATE_HOME": str(self.root.parent / "xdg-state"),
            "AGENT_HOME": str(ROOT),
            "RECOVERY_CAPTURE": str(capture),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        })
        script = f'''import {{ pathToFileURL }} from "node:url";
const {{ AgentHarnessGuards }} = await import(pathToFileURL({json.dumps(str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))}));
const hooks = await AgentHarnessGuards({{client: {{app: {{log: async () => {{}}}}, session: {{}}}}, directory: process.cwd()}});
await hooks.event({{event: {{type: "session.created", properties: {{info: {{id: "worker-session"}}}}}}}});
hooks.dispose();
'''
        run = subprocess.run(["node", "--input-type=module", "-e", script], env=env,
                             cwd=str(self.root), capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (not capture.exists() or len(capture.read_text().splitlines()) < 2):
            time.sleep(0.02)
        calls = capture.read_text().splitlines()
        self.assertEqual(len(calls), 2, calls)
        for call in calls:
            jobs, state, peer, xdg, agent_home, command = call.split("\t", 5)
            self.assertEqual((jobs, state, peer, xdg, agent_home), (
                env["AGENT_DISPATCH_JOBS"], env["HARNESS_STATE_ROOT"],
                env["AGENT_PEER_LEDGER_ROOT"], env["XDG_STATE_HOME"], env["AGENT_HOME"],
            ))
            self.assertIn("__ensure-obligations", command)
            self.assertIn("--lifecycle-root", command)
            self.assertIn(str(ROOT.resolve()), command)

    def test_opencode_main_session_activation_owns_recovery_when_carrier_is_available(self):
        self.root.mkdir(parents=True, exist_ok=True)
        capture = self.root.parent / "opencode-main-recovery-calls.tsv"
        bin_dir = self.root.parent / "main-fixture-bin"
        bin_dir.mkdir()
        fake_python = bin_dir / "python3"
        fake_python.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$arg\" = '__ensure-obligations' ]; then printf 'ensure\\n' >> \"$RECOVERY_CAPTURE\"; exit 0; fi\n"
            "  if [ \"$arg\" = 'activate' ]; then printf 'activate\\n' >> \"$RECOVERY_CAPTURE\"; printf '{\"text\":\"\",\"records\":[]}\\n'; exit 0; fi\n"
            "done\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_python.chmod(0o755)
        env = os.environ.copy()
        env.update({
            "AGENT_SESSION_ROLE": "",
            "AGENT_DISPATCH_CHILD": "",
            "AGENT_DISPATCH_DEPTH": "",
            "OPENCODE_DISPATCH_SLUG": "",
            "RECOVERY_CAPTURE": str(capture),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        })
        script = f'''import {{ pathToFileURL }} from "node:url";
const {{ AgentHarnessGuards }} = await import(pathToFileURL({json.dumps(str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))}));
const hooks = await AgentHarnessGuards({{client: {{app: {{log: async () => {{}}}}, session: {{promptAsync: async () => ({{response: {{ok: true}}}})}}}}, directory: process.cwd()}});
await hooks.event({{event: {{type: "session.created", properties: {{info: {{id: "main-session"}}}}}}}});
hooks.dispose();
'''
        run = subprocess.run(["node", "--input-type=module", "-e", script], env=env,
                             cwd=str(self.root), capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (not capture.exists()
              or len(capture.read_text().splitlines()) < 2):
            time.sleep(0.02)
        calls = capture.read_text().splitlines()
        self.assertEqual(calls.count("ensure"), 1, calls)
        self.assertEqual(calls.count("activate"), 1, calls)


class DetachedCommonRecoveryTest(IsolatedRootMixin, unittest.TestCase):
    def test_real_sessionstart_reconnects_the_same_pending_batch_without_a_prompt(self):
        jobs_path = self.root / "jobs.log"
        jobs_path.parent.mkdir(parents=True, exist_ok=True)
        jobs_path.write_text("".join(
            "2026-10-18T00:00:00Z\topen\t/repo\t/wt\t" + attempt + "\t" + ",".join((
                "attempt_schema_version=2", "dispatch_depth=2", "transport=headless",
                "execution_surface=registered-headless", "registered_worker=1",
                f"attempt_id={attempt}", "parent_attempt_id=att-r6-parent", "note=fixture",
            )) + "\n" for attempt in ("att-r6-a", "att-r6-b")
        ), encoding="utf-8")
        args = SimpleNamespace(
            jobs=jobs_path,
            sealed_batch_id="batch-r6-fixture",
            parent_attempt_id="att-r6-parent",
            parent_session_id=None,
            attempt_id=["att-r6-a", "att-r6-b"],
            delivery_parent_id="att-r6-parent",
            control_socket=self.root.parent / "control.sock",
            queue_socket=None,
            thread_id=None,
            interval=0.05,
            timeout=120.0,
        )
        duty_id, before = OBLIGATIONS.create(args)
        original_jobs = jobs_path.read_bytes()

        lifecycle_root = self.root.parent / "fixture-lifecycle"
        fixture_utilities = lifecycle_root / "utilities"
        fixture_utilities.mkdir(parents=True)
        (lifecycle_root / "hooks").mkdir()
        for source in (ROOT / "utilities").iterdir():
            if source.name == "peer-steward.py":
                continue
            target = fixture_utilities / source.name
            target.symlink_to(source, target_is_directory=source.is_dir())
        fixture_start = lifecycle_root / "adapters/codex/hooks/sessionstart-lifecycle.py"
        fixture_start.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "adapters/codex/hooks/sessionstart-lifecycle.py", fixture_start)
        wrapper_pid_file = self.root.parent / "common-entry.pid"
        wrapper_env_file = self.root.parent / "common-entry-env.json"
        exec_marker = self.root.parent / "common-entry-exec.ns"
        real_entry = ROOT / "utilities/peer-steward.py"
        (fixture_utilities / "peer-steward.py").write_text(
            "import json,os,sys,time\n"
            "from pathlib import Path\n"
            "Path(os.environ['COMMON_ENTRY_PID_FILE']).write_text(str(os.getpid()))\n"
            "Path(os.environ['COMMON_ENTRY_ENV_FILE']).write_text(json.dumps({"
            "'env':{k:os.environ.get(k) for k in ('AGENT_DISPATCH_JOBS','HARNESS_STATE_ROOT','AGENT_PEER_LEDGER_ROOT','XDG_STATE_HOME','AGENT_HOME')},"
            "'args':sys.argv[1:]}))\n"
            "time.sleep(1.5)\n"
            "Path(os.environ['COMMON_ENTRY_EXEC_MARKER']).write_text(str(time.monotonic_ns()))\n"
            f"os.execv(sys.executable,[sys.executable,{str(real_entry)!r},*sys.argv[1:]])\n",
            encoding="utf-8",
        )
        (lifecycle_root / "core").mkdir()
        fixture_agent_home = self.root.parent / "fixture-agent-home"
        (fixture_agent_home / "core").mkdir(parents=True)
        (fixture_agent_home / "core/CORE.md").write_text("fixture home\n")
        harness = self.root.parent / "run-real-hook.py"
        harness.write_text(
            "import importlib.util,json,os,sys\n"
            "from pathlib import Path\n"
            f"hook_path=Path({str(fixture_start)!r})\n"
            f"sys.path.insert(0,{str(lifecycle_root / 'utilities')!r})\n"
            "spec=importlib.util.spec_from_file_location('r6_hook',hook_path); hook=importlib.util.module_from_spec(spec); spec.loader.exec_module(hook)\n"
            "sys.stdin=__import__('io').StringIO(json.dumps({'session_id':'fixture-session','hook_event_name':'SessionStart','source':'startup'}))\n"
            "raise SystemExit(hook.main())\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update({
            "HOME": str(self.root.parent / "home"),
            "XDG_STATE_HOME": str(self.root.parent / "xdg-state"),
            "HARNESS_STATE_ROOT": str(self.root.parent / "harness-state"),
            "AGENT_PEER_LEDGER_ROOT": str(self.root.parent / "peer-ledger"),
            "AGENT_DISPATCH_JOBS": str(jobs_path),
            "AGENT_HOME": str(fixture_agent_home),
            # This partial lifecycle fixture has recovery only, no memory runtime.
            "CODEX_SESSION_MEMORY_INJECT": "0",
            "COMMON_ENTRY_PID_FILE": str(wrapper_pid_file),
            "COMMON_ENTRY_ENV_FILE": str(wrapper_env_file),
            "COMMON_ENTRY_EXEC_MARKER": str(exec_marker),
        })
        wrapper_pid = observer_pid = None
        try:
            started_ns = time.monotonic_ns()
            hook = subprocess.Popen([sys.executable, str(harness)], env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            output, error = hook.communicate(timeout=5)
            hook_exit_ns = time.monotonic_ns()
            self.assertEqual(hook.returncode, 0, error.decode("utf-8", "replace"))
            self.assertLess(hook_exit_ns - started_ns, 10_000_000_000)

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not exec_marker.exists():
                time.sleep(0.02)
            self.assertTrue(exec_marker.exists(), "detached request did not reach the real common entry")
            wrapper_pid = int(wrapper_pid_file.read_text())
            exec_ns = int(exec_marker.read_text())
            self.assertGreater(exec_ns, hook_exit_ns,
                               "real common entry began before its requesting hook exited")
            snapshot = json.loads(wrapper_env_file.read_text())
            self.assertEqual(snapshot["env"], {
                "AGENT_DISPATCH_JOBS": env["AGENT_DISPATCH_JOBS"],
                "HARNESS_STATE_ROOT": env["HARNESS_STATE_ROOT"],
                "AGENT_PEER_LEDGER_ROOT": env["AGENT_PEER_LEDGER_ROOT"],
                "XDG_STATE_HOME": env["XDG_STATE_HOME"],
                "AGENT_HOME": env["AGENT_HOME"],
            })
            self.assertEqual(snapshot["args"], [
                "__ensure-obligations", "--lifecycle-root", str(lifecycle_root),
            ])

            deadline = time.monotonic() + 5
            after = OBLIGATIONS.read(jobs_path, duty_id)
            while (after is None or not after.get("observer")) and time.monotonic() < deadline:
                time.sleep(0.02)
                after = OBLIGATIONS.read(jobs_path, duty_id)
            self.assertIsNotNone(after)
            observer = after["observer"]
            self.assertIsInstance(observer.get("pid"), int)
            observer_pid = observer["pid"]
            self.assertEqual(after["id"], before["id"])
            self.assertEqual(after["identity"], before["identity"])
            self.assertEqual(after["identity"]["attempt_ids"], ["att-r6-a", "att-r6-b"])
            self.assertEqual(after["identity"]["delivery_parent_id"], "att-r6-parent")
            self.assertEqual(after["effective_attempts"], ["att-r6-a", "att-r6-b"])
            self.assertEqual(after["state"], "observing")
            self.assertIsNone(after["outcome"])
            self.assertEqual(after["delivery"], "pending")
            self.assertEqual(jobs_path.read_bytes(), original_jobs,
                             "recovery replayed or rewrote a worker assignment")
            cmdline = Path(f"/proc/{observer_pid}/cmdline").read_bytes().replace(b"\0", b" ")
            self.assertIn(b"codex-managed-completion.py", cmdline)
            self.assertIn(b"--resume-obligation", cmdline)
            self.assertNotIn(b"dispatch-headless", cmdline)
            self.assertEqual(output, b"", "startup recovery must not render pending prompt context")
        finally:
            for pid in (observer_pid, wrapper_pid):
                if pid is not None:
                    try:
                        os.kill(pid, 15)
                    except ProcessLookupError:
                        pass
            for pid in (observer_pid, wrapper_pid):
                if pid is None:
                    continue
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.02)


class NativeReceivingTurnRetentionTest(unittest.TestCase):
    def test_completion_receipt_is_ackable_only_after_exact_turn_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "jobs.log"
            jobs.touch()
            record = {"delivery_id": "delivery-exact", "recipient_kind": "codex-native-queue",
                "attempt_ids": ["att-exact"], "receipt": {"children": [{"attempt_id": "att-exact"}]}}
            binding = {"thread_id": "sid-exact", "turn_id": "turn-exact", "status": "inProgress"}
            prompt = "Exact hook prompt\nOUTPUT_FORMAT_CANARY: exact JSON"
            with mock.patch.object(SWEEP, "record_jobs", return_value=jobs), \
                 mock.patch("peer_obligations.retain_registered_completion", return_value=True) as retain:
                ackable = SWEEP.retain_receiving_turn(
                    [(root, [record])], "sid-exact", binding, request_context=prompt)
                self.assertEqual(ackable, {(str(root), "delivery-exact")})
                self.assertEqual(retain.call_count, 1)
                self.assertEqual(retain.call_args.kwargs["receiving_turn"], binding)
                self.assertEqual(retain.call_args.kwargs["request_context"], prompt)
                self.assertEqual(SWEEP.retain_receiving_turn([(root, [record])], "sid-exact", None), set())
                self.assertEqual(retain.call_count, 1)

            notice = {"delivery_id": "delivery-notice", "receipt": {"kind": "supervision"}}
            self.assertEqual(SWEEP.retain_receiving_turn([(root, [notice])], "sid-exact", None),
                             {(str(root), "delivery-notice")})


class ReplacedSessionNoticeTest(IsolatedRootMixin, unittest.TestCase):
    """#1410: a plain `/clear` leaves the earlier session's completion with no recipient.

    The seat ledger is written by the real SessionStart writer (`session_tidy.run_hook`), so the
    sessions the notice reads are the ones a real `/clear` leaves; only the process ancestry
    walk and the herdr pane proof are fixed."""

    PANE = "fixture:clear-pane"
    CARRIER = "claude-parent-runtime"

    def setUp(self):
        super().setUp()
        import dispatch_contract_process as process
        import pane_ownership
        self.process = process
        _visibility, start, _state = process._proc_observation(os.getpid())
        self.triple = (str(os.getpid()), str(start), process.process_namespace_identity(os.getpid()))
        self.assertTrue(all(self.triple), self.triple)
        self.jobs = self.root / "jobs.log"
        # A user's own prompt hook runs in a plain environment, not in a worker's.
        plain = {key: os.environ[key] for key in (
            "HOME", "XDG_STATE_HOME", "HARNESS_STATE_ROOT", "AGENT_DISPATCH_JOBS",
            "AGENT_PEER_LEDGER_ROOT", "AGENT_HOME", "PATH") if key in os.environ}
        self.enterContext(mock.patch.dict(os.environ, {**plain, "HERDR_PANE_ID": self.PANE}, clear=True))
        self.enterContext(mock.patch.object(
            pane_ownership, "verified_pane", side_effect=lambda value, *a, **kw: value or ""))
        self.enterContext(mock.patch.object(process, "runtime_ancestry_binding",
                                            return_value=self.triple))
        self.enterContext(mock.patch.object(peer_obligations, "request_dispatch_reconciliation"))

    def _completion(self, attempt="att-clear-owner", sid="sess-A", **changes):
        """A finished registered worker whose completion record sits open under `sid`."""
        import dispatch_completion_join as join
        import dispatch_contract as D

        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(0o700)
        route_hash = "sha256:" + "a" * 64
        metadata = {
            "attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "attempt_id": attempt,
            "parent_attempt_id": "att-clear-parent", "worker_type": "owner", "harness": "claude",
            "parent_sid": sid, "parent_harness": "claude", "parent_completion_delivery": self.CARRIER,
            "route_id": "rt-" + "a" * 16, "route_hash": route_hash, "route_node": "execute",
            "artifact_root": str(self.root / "artifacts"),
            "parent_runtime_pid": self.triple[0], "parent_runtime_pid_start": self.triple[1],
            "parent_runtime_ns": self.triple[2],
        }
        metadata.update(changes)
        pipe = ",".join(f"{key}={value}" for key, value in metadata.items())
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(f"2026-10-23T00:00:00Z\topen\t{self.root}\t{self.root}\texecute\t{pipe}\n")
        self.assertTrue(D.close_attempt_row(self.jobs, attempt, "fixture-complete"))
        self.assertIsNotNone(join.materialize_after_terminal_close(self.jobs, attempt))
        row = join.current_attempt_row(self.jobs, attempt)
        record = PD.read(self.root, sid, row.metadata["delivery_id"])
        self.assertEqual((record["state"], record["recipient_kind"]), ("pending", self.CARRIER))
        return row.metadata, record

    def _start(self, sid, source):
        import session_tidy
        session_tidy.run_hook("claude", "start", sid, source=source, cwd=str(self.root),
                              env=dict(os.environ), render_context=False)

    def _ledger(self, sid="sess-B"):
        import dispatch_seat_handover as handover
        import session_tidy
        seat = handover.pane_seat(os.environ, "claude", sid)
        self.assertIsNotNone(seat)
        return session_tidy.physical_seat(seat)

    def _prompt(self, sid, event="UserPromptSubmit", chars=None, prompt_id=None, transcript=None):
        out = io.StringIO()
        payload = {"session_id": sid, "hook_event_name": event}
        if prompt_id:
            payload["prompt_id"] = prompt_id
        extra = [mock.patch.object(HOOK, "CLAUDE_CONTEXT_CHARS", chars)] if chars else []
        if transcript is not None:
            runtime_home, path = transcript
            payload["transcript_path"] = str(path)
            extra.append(mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(runtime_home)}))
        with contextlib.ExitStack() as stack:
            for patcher in extra:
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(HOOK, "resolve_agent_home", return_value=ROOT))
            stack.enter_context(patch_split(HOOK, "dispatch_state_roots", return_value=(self.root,)))
            stack.enter_context(mock.patch.object(HOOK, "request_obligation_reconciliation"))
            stack.enter_context(mock.patch.object(
                sys, "stdin", io.StringIO(json.dumps(payload))))
            stack.enter_context(mock.patch.object(sys, "stdout", out))
            self.assertEqual(HOOK.main(), 0)
        text = out.getvalue()
        return json.loads(text)["hookSpecificOutput"]["additionalContext"] if text else ""

    def _carrier(self):
        """The follow-through carrier with its per-turn state under this test's root."""
        import codex_turn_carrier as carrier
        self.enterContext(mock.patch.object(carrier, "_roots", return_value=[self.root]))
        return carrier

    def _state(self, record):
        current = PD.read(self.root, "sess-A", record["delivery_id"])
        return current["state"], current.get("expiry_reason")

    def _carried(self, record, *, sent=True, lease_seconds=30):
        """Carrier 1 (the earlier session's asyncRewake waiter) took the record, maybe sent it."""
        owner = "claude-async-rewake:fixture"
        PD.claim(self.root, "sess-A", record["delivery_id"], claim_owner=owner,
                 lease_seconds=lease_seconds, require_generation_proof=False)
        if sent:
            PD.mark_sent_ambiguous(self.root, "sess-A", record["delivery_id"], claim_owner=owner)
        return PD.read(self.root, "sess-A", record["delivery_id"])

    def _transcript(self, sid, *records, died=False):
        """`sid`'s native transcript, holding the wake that carried each record's exact receipt and the model's reply
        to it, or, when the turn ``died``, the usage-limit error Claude Code writes in the reply's place."""
        import claude_project_dir
        import dispatch_recipient_receipt as recipient_receipt
        runtime_home = self.root.parent / ("claude-home-" + uuid.uuid4().hex[:8])
        project = runtime_home / "projects" / claude_project_dir.encode_project_dir(str(self.root))
        project.mkdir(parents=True)
        path = project / (sid + ".jsonl")
        markers = "".join(recipient_receipt.receipt_marker(record, "sess-A") for record in records)
        path.write_text(json.dumps({
            "type": "user", "sessionId": sid,
            "origin": {"kind": "task-notification", "producer": "session-task"},
            "promptSource": "system", "turnOrigin": "task_notification",
            "message": {"content": ("<task-notification><task-id>fixture</task-id>"
                                    "<summary>Stop hook feedback</summary>" + markers
                                    + "</task-notification>")},
        }) + "\n" + json.dumps({
            "type": "assistant", "sessionId": sid,
            **({"isApiErrorMessage": True, "error": "rate_limit", "apiErrorStatus": 429} if died else {}),
            "message": {"id": "msg-1", "role": "assistant", "model": "<synthetic>" if died else "claude-fixture",
                        "content": [{"type": "text", "text": "You've hit your limit" if died else "Read."}]},
        }) + "\n", encoding="utf-8")
        return runtime_home, path

    def test_a_completion_whose_turn_died_unread_is_told_once_to_the_session_a_clear_starts(self):
        """12-23: the wake reached the earlier conversation, its model call met the usage limit, and the person typed
        `/clear`. The model had read nothing, so the next conversation is told of the completion, once."""
        for died in (True, False):
            with self.subTest(died=died):
                meta, record = self._completion(attempt="att-clear-died-%s" % died)
                self._start("sess-A", "startup")
                carried = self._carried(record, lease_seconds=0.000001)
                self._prompt("sess-A", transcript=self._transcript("sess-A", carried, died=died))
                self.assertEqual(self._state(record)[0], "sent-ambiguous" if died else "acked")
                self._start("sess-B", "clear")
                told = [meta["attempt_id"] in self._prompt("sess-B") for _prompt in range(3)]
                self.assertEqual(told, [died, False, False])

    def test_a_completion_answered_before_a_clear_but_not_closed_yet_is_not_told_again(self):
        """The model replied and the person cut the turn (no Stop) and typed `/clear` before anybody closed the record."""
        meta, record = self._completion()
        self._start("sess-A", "startup")
        home, _path = self._transcript("sess-A", self._carried(record, lease_seconds=0.000001))
        self._start("sess-B", "clear")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}):
            self.assertNotIn(meta["attempt_id"], self._prompt("sess-B"))
        self.assertEqual(self._state(record)[0], "acked")

    def test_next_prompt_in_the_same_runtime_shows_one_notice_then_the_record_expires(self):
        import dispatch_seat_handover as handover
        import session_tidy
        meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        ledger = self._ledger()
        # What a plain `/clear` leaves in the seat ledger: both sessions on one pane seat, no
        # handover and no lineage from A to B.
        self.assertEqual(sorted(sid for _name, sid in session_tidy.session_summary(ledger)),
                         ["sess-A", "sess-B"])
        self.assertIsNone(handover.read_snapshot(ledger.key))
        self.assertEqual(handover.effective_parent(meta, self.jobs), "sess-A")
        before = session_tidy._read_ledger_lines(ledger)

        context = self._prompt("sess-B")
        notices = [line for line in context.splitlines()
                   if line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)]
        self.assertEqual(len(notices), 1, context)
        self.assertIn("route_id=" + meta["route_id"], notices[0])
        self.assertIn("attempt_id=att-clear-owner", notices[0])
        self.assertIn("previous_session=sess-A", notices[0])
        for word in ("required_action", "resume_command", "parent_next", "correction_command"):
            self.assertNotIn(word, notices[0])
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))
        # Nothing was written to the ledger or to any lineage, and the notice is not repeated.
        self.assertEqual(session_tidy._read_ledger_lines(ledger), before)
        self.assertIsNone(handover.read_snapshot(ledger.key))
        self.assertEqual(self._prompt("sess-B"), "")

    def test_a_failure_while_collecting_notices_leaves_the_context_without_any_notice_line(self):
        _meta, record = self._completion()
        _own_meta, own = self._completion("att-clear-own", "sess-B")
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        real = SWEEP.replaced_session_notices([self.root], "sess-B")
        self.assertEqual(len(real), 1)

        def yields_one_then_fails(*_args, **_kwargs):
            yield real[0]
            raise RuntimeError("collection failed")

        with mock.patch.object(HOOK, "replaced_session_notices", side_effect=yields_one_then_fails):
            context = self._prompt("sess-B")
        # The prompt is not blocked and the ordinary delivery is kept, but no half-collected notice
        # line is attached and nothing is settled for it.
        self.assertIn("attempt_id=att-clear-own", context)
        self.assertNotIn(SWEEP.REPLACED_NOTICE_PREFIX, context)
        self.assertEqual(PD.read(self.root, "sess-B", own["delivery_id"])["state"], "acked")
        self.assertEqual(self._state(record), ("pending", None))

    def test_a_root_listed_twice_gives_one_notice(self):
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        notices = SWEEP.replaced_session_notices([self.root, self.root], "sess-B")
        self.assertEqual([item.record["delivery_id"] for item in notices], [record["delivery_id"]])
        self.assertEqual(SWEEP.settle_replaced_session_notices(notices), 1)
        self.assertEqual(SWEEP.replaced_session_notices([self.root], "sess-B"), [])

    def test_a_notice_is_added_to_the_prompt_context_that_is_already_there(self):
        _meta, record = self._completion()
        own_meta, own = self._completion("att-clear-own", "sess-B")
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        context = self._prompt("sess-B")
        self.assertIn("attempt_id=att-clear-own", context)
        self.assertEqual(sum(line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)
                             for line in context.splitlines()), 1)
        self.assertEqual(PD.read(self.root, "sess-B", own["delivery_id"])["state"], "acked")
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))

    def test_follow_through_state_gets_only_the_ordinary_record_when_a_notice_is_shown_with_it(self):
        # #1512 (PG-44): the prompt tells the follow-through state what it showed. A notice line is
        # information with nothing to act on, so it is neither an owed item nor a rendered record.
        carrier = self._carrier()
        _meta, record = self._completion()
        _own_meta, own = self._completion("att-clear-own", "sess-B")
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        with mock.patch.object(carrier, "note_received", wraps=carrier.note_received) as noted:
            context = self._prompt("sess-B", prompt_id="turn-1")
        self.assertIn("attempt_id=att-clear-own", context)
        self.assertIn(SWEEP.REPLACED_NOTICE_PREFIX, context)
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))
        noted.assert_called_once()
        args, kwargs = noted.call_args
        self.assertEqual(args[:2], ("sess-B", "turn-1"))
        self.assertEqual(kwargs["rendered"], [own["delivery_id"]])
        self.assertEqual([item.get("attempt_id") for item in args[2]], ["att-clear-own"])
        state = carrier.read_state("sess-B", "turn-1", self.root)
        self.assertEqual(state["rendered"], [own["delivery_id"]])
        self.assertEqual([item.get("attempt_id") for item in state["owed"]], ["att-clear-own"])
        self.assertNotIn(record["delivery_id"], json.dumps(state))
        self.assertNotIn("att-clear-owner", json.dumps(state))

    def test_follow_through_state_is_untouched_when_the_prompt_shows_only_a_notice(self):
        # A prompt that shows only the notice keeps the follow-through state exactly as a prompt
        # with nothing to show does (the hook returned before it recorded anything): no state is
        # started for the turn and the Stop pass has nothing to continue.
        carrier = self._carrier()
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        with mock.patch.object(carrier, "note_received", wraps=carrier.note_received) as noted:
            context = self._prompt("sess-B", prompt_id="turn-1")
        self.assertEqual([line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)
                          for line in context.splitlines()], [True])
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))
        noted.assert_not_called()
        self.assertFalse(carrier._state_path("sess-B", self.root).exists())
        self.assertEqual(carrier.read_state("sess-B", "turn-1", self.root), {})
        self.assertEqual(carrier.follow_through("sess-B", "turn-1", self.root), "")
        # The same prompt with nothing at all to show also leaves no state.
        self.assertEqual(self._prompt("sess-B", prompt_id="turn-2"), "")
        self.assertFalse(carrier._state_path("sess-B", self.root).exists())

    def test_the_notice_waits_for_the_next_prompt_when_it_does_not_fit_whole(self):
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        self.assertEqual(self._prompt("sess-B", chars=20), "")
        self.assertEqual(self._state(record), ("pending", None))
        self.assertIn(SWEEP.REPLACED_NOTICE_PREFIX, self._prompt("sess-B"))
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))

    def test_no_notice_unless_the_exact_runtime_and_original_parent_still_hold(self):
        import dispatch_seat_handover as handover
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        # (a) Another runtime: any one part of the recorded binding differing is enough.
        for index in range(3):
            other = list(self.triple)
            other[index] = other[index] + "0"
            with self.subTest(binding=index), mock.patch.object(
                    self.process, "runtime_ancestry_binding", return_value=tuple(other)):
                self.assertEqual(self._prompt("sess-B"), "")
                self.assertEqual(self._state(record), ("pending", None))
        with mock.patch.object(self.process, "runtime_ancestry_binding", return_value=None):
            self.assertEqual(self._prompt("sess-B"), "")
        # (b) A handover made another session the recipient: the ordinary delivery owns it.
        with mock.patch.object(handover, "effective_parent", return_value="sess-B"):
            self.assertEqual(self._prompt("sess-B"), "")
        self.assertEqual(self._state(record), ("pending", None))
        # (c) A session start only observes; nothing is shown or expired.
        self.assertEqual(self._prompt("sess-B", event="SessionStart"), "")
        self.assertEqual(self._state(record), ("pending", None))
        # (d) A pane-less terminal has no seat to read.
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": ""}):
            self.assertEqual(self._prompt("sess-B"), "")
        self.assertEqual(self._state(record), ("pending", None))
        # (e) An exhausted pass budget leaves it for the next prompt.
        self.assertEqual(SWEEP.replaced_session_notices([self.root], "sess-B", deadline_ns=0), [])
        self.assertEqual(self._state(record), ("pending", None))
        # (f) The session that holds the record is served by the ordinary delivery, with no
        # notice line of its own.
        context = self._prompt("sess-A")
        self.assertNotIn(SWEEP.REPLACED_NOTICE_PREFIX, context)
        self.assertEqual(self._state(record), ("acked", None))

    def test_a_completion_the_earlier_wake_already_put_into_this_conversation_is_acked_without_a_line(self):
        # Y1: A's asyncRewake waiter is bound to the process, so after a plain `/clear` its wake
        # lands in B's conversation. Its full receipt is there; a "holds no task" line would
        # contradict it, and an expiry would say it was not delivered. It is ACKed as received.
        _meta, record = self._completion()
        carried = self._carried(record)
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        transcript = self._transcript("sess-B", carried)
        context = self._prompt("sess-B", transcript=transcript)
        self.assertFalse(any(line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)
                             for line in context.splitlines()), context)
        acked = PD.read(self.root, "sess-A", record["delivery_id"])
        self.assertEqual((acked["state"], acked["acked_by"]), ("acked", "native-receipt:claude:sess-B"))
        self.assertEqual(self._prompt("sess-B", transcript=transcript), "")

    def test_a_carried_completion_not_found_here_gets_a_neutral_line_then_expires(self):
        # Y1: carried, but its receipt is not in this session's transcript (it reached the earlier
        # session before the `/clear`). The line neither grants nor cancels anything.
        _meta, record = self._completion()
        self._carried(record)
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        context = self._prompt("sess-B", transcript=self._transcript("sess-B"))
        notices = [line for line in context.splitlines()
                   if line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)]
        self.assertEqual(len(notices), 1, context)
        self.assertIn("neither adds to nor cancels that receipt", notices[0])
        self.assertNotIn("holds no task", notices[0])
        self.assertIn("you may tell the person in one line", notices[0])
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))

    def test_a_completion_a_carrier_holds_now_is_left_to_that_carrier(self):
        # A live claim is a carrier sending right now: no line and no expiry until its lease lapses.
        # The lapse is written into the record (no wait), as other lease tests here do.
        _meta, record = self._completion()
        self._carried(record, sent=False, lease_seconds=600)
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        self.assertEqual(self._prompt("sess-B"), "")
        self.assertEqual(self._state(record), ("claimed", None))
        path = PD.record_path(self.root, "sess-A", record["delivery_id"])
        value = json.loads(path.read_text())
        value["claim_deadline_ns"] = 0
        path.write_text(json.dumps(value))
        context = self._prompt("sess-B")
        # Nothing recorded a send, so the line says the reach is unknown, not "already carried".
        self.assertIn("(a carrier took it once and whether it reached any session is unknown; "
                      "this line neither adds to nor cancels it; you may tell the person in one line)",
                      context)
        self.assertNotIn("already carried once", context)
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))

    def _back_and_received(self, record, sid="sess-A", source="resume"):
        """`sid` comes back in the same process and its own prompt takes its completion."""
        self._start(sid, source)
        context = self._prompt(sid)
        self.assertIn(record["delivery_id"], context)
        self.assertFalse(any(line.startswith(SWEEP.REPLACED_NOTICE_PREFIX) for line in context.splitlines()))
        self.assertEqual(self._state(record)[0], "acked")

    def test_only_a_plain_clear_start_reads_the_earlier_session_completion(self):
        # 🔴 1 (RV-PR1857): a session reached in the same process by resume, select, fork, a startup
        # start or a start with no source is not a replacement. Its prompt shows nothing and expires
        # nothing; the original session comes back and takes its completion through its own prompt.
        for moved, back in (("resume", "resume"), ("select", "select"), ("fork", "resume"),
                            ("startup", "resume"), ("", "resume")):
            with self.subTest(moved=moved or "none", back=back):
                attempt = "att-moved-" + (moved or "none")
                _meta, record = self._completion(attempt)
                self._start("sess-A", "startup")
                self._start("sess-X-" + (moved or "none"), moved)
                self.assertEqual(self._prompt("sess-X-" + (moved or "none")), "")
                self.assertEqual(self._state(record), ("pending", None))
                self._back_and_received(record, source=back)

    def test_a_same_session_compact_neither_replaces_nor_breaks_a_clear(self):
        # A `/compact` keeps the session id: the session itself still receives its completion, and a
        # session a plain `/clear` started keeps reading the one it replaced after it compacts.
        _meta, own = self._completion("att-compact-own")
        self._start("sess-A", "startup")
        self._start("sess-A", "compact")
        self._back_and_received(own, source="compact")
        _meta, record = self._completion("att-compact-cleared")
        self._start("sess-B", "clear")
        self._start("sess-B", "compact")
        context = self._prompt("sess-B")
        self.assertEqual(sum(line.startswith(SWEEP.REPLACED_NOTICE_PREFIX) for line in context.splitlines()), 1)
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))

    def test_a_chain_of_plain_clears_reaches_back_until_another_start_source(self):
        # A ->clear-> B ->clear-> C: C's prompt reads A's completion.
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        self._start("sess-C", "clear")
        context = self._prompt("sess-C")
        notices = [line for line in context.splitlines() if line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)]
        self.assertEqual(len(notices), 1, context)
        self.assertIn("previous_session=sess-A", notices[0])
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))
        # C ->resume-> D ->clear-> E: E replaced D only. C was left by a resume and may come back,
        # so E's prompt reads D's completion and leaves C's alone.
        _meta, left = self._completion("att-chain-left", "sess-C")
        _meta, replaced = self._completion("att-chain-replaced", "sess-D")
        self._start("sess-D", "resume")
        self._start("sess-E", "clear")
        context = self._prompt("sess-E")
        notices = [line for line in context.splitlines() if line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)]
        self.assertEqual([("previous_session=sess-D" in line) for line in notices], [True], context)
        self.assertEqual(PD.read(self.root, "sess-C", left["delivery_id"])["state"], "pending")
        self.assertEqual(PD.read(self.root, "sess-D", replaced["delivery_id"])["expiry_reason"],
                         "recipient-session-replaced")

    def _prompt_row(self, sid):
        """The session's prompt hook wrote its row: it was active, whether or not its start was recorded."""
        import session_tidy
        session_tidy.run_hook("claude", "prompt", sid, cwd=str(self.root), env=dict(os.environ),
                              render_context=False)

    def test_a_missing_start_row_stops_the_chain(self):
        # RV-PR1857 2nd 🔴 (a): A ->resume-> X ->clear-> B, but X's start row was never written (the
        # background SessionStart hook did not finish); X's prompt row shows it was there. The row
        # before B's clear is A's start, yet B did not replace A: nothing is inferred.
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._prompt_row("sess-X")
        self._start("sess-B", "clear")
        self.assertEqual(self._prompt("sess-B"), "")
        self.assertEqual(self._state(record), ("pending", None))
        self._back_and_received(record)

    def test_a_start_row_recorded_after_the_clear_stops_the_chain(self):
        # RV-PR1857 2nd 🔴 (b): A ->fork-> X ->clear-> B, but X's start row landed after B's. B's clear
        # then seems to follow A directly; another session's later start makes it ambiguous.
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        self._start("sess-X", "fork")
        self.assertEqual(self._prompt("sess-B"), "")
        self.assertEqual(self._state(record), ("pending", None))
        self._back_and_received(record)

    def test_a_repeated_session_ends_the_walk(self):
        # A real `/clear` always gives a new id, so a repeat comes only from a damaged ledger: the walk
        # stops at it instead of reaching this session again.
        import session_tidy
        seat = session_tidy.Seat("pane", "fixture-key", "fixture:pane", "claude", "")
        rows = [{"event": "start", "harness": "claude", "sid": sid, "source": "clear", "ts": at}
                for at, sid in enumerate(("sess-A", "sess-B", "sess-A"), 1)]
        self.assertEqual(session_tidy.plain_clear_predecessors(seat, "claude", "sess-A", rows=rows),
                         ["sess-B"])

    def test_a_resume_after_a_clear_breaks_the_chain(self):
        # A ->clear-> B ->resume-> X: X does not read A's completion.
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        self._start("sess-X", "resume")
        self.assertEqual(self._prompt("sess-X"), "")
        self.assertEqual(self._state(record), ("pending", None))

    def test_a_clear_then_a_same_process_resume_of_the_earlier_session_finds_the_line_stood_in(self):
        # 🟡 3 (a), kept on purpose: after a plain `/clear` the line stands in for the receipt. When the
        # earlier session is resumed in the same process afterwards, its completion is already settled.
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        self.assertIn(SWEEP.REPLACED_NOTICE_PREFIX, self._prompt("sess-B"))
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))
        self._start("sess-A", "resume")
        self.assertNotIn(record["delivery_id"], self._prompt("sess-A"))
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))

    def test_a_never_sent_completion_keeps_the_no_task_line(self):
        _meta, record = self._completion()
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        context = self._prompt("sess-B", transcript=self._transcript("sess-B"))
        self.assertIn("(notice only; this session holds no task from it; "
                      "you may tell the person in one line)", context)
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))

    def _sealed_report(self, attempt, name="final_report.md", *, envelope=True):
        """A route file the owner row names and, when `envelope`, the primary path the route close
        sealed in that attempt's terminal slot (what the completion summary names as its artifact)."""
        from dispatch_terminal_commit import terminal_slot
        route_id = "rt-" + "a" * 16
        route_file = self.root / "routes" / (attempt + ".json")
        route_file.parent.mkdir(parents=True, exist_ok=True)
        route_file.write_text(json.dumps({"route_id": route_id, "artifact_root": str(self.root / "artifacts")}))
        report = self.root / "artifacts" / attempt / name
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# report\n", encoding="utf-8")
        if envelope:
            slot = terminal_slot(self.root / "artifacts", route_id, attempt)
            slot.mkdir(parents=True, exist_ok=True)
            (slot / "owner-envelope.json").write_text(json.dumps({"primary_path": str(report),
                                                                   "owner_attempt_id": attempt}))
        return str(route_file), str(report)

    def test_the_line_names_the_report_the_route_close_sealed_in_every_form(self):
        # 🟡 2: the session a plain `/clear` started gets the way to the result, not only its ids.
        # Never-sent, sent, and lapsed-claim records follow the same rule.
        reports = {}
        for state in ("pending", "sent-ambiguous", "claimed"):
            attempt = "att-report-" + state
            route_file, reports[state] = self._sealed_report(attempt)
            _meta, record = self._completion(attempt, route_file=route_file)
            if state != "pending":
                self._carried(record, sent=state == "sent-ambiguous", lease_seconds=600)
                if state == "claimed":
                    path = PD.record_path(self.root, "sess-A", record["delivery_id"])
                    value = json.loads(path.read_text())
                    value["claim_deadline_ns"] = 0
                    path.write_text(json.dumps(value))
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        context = self._prompt("sess-B")
        notices = {line.split("attempt_id=att-report-", 1)[1].split(" ", 1)[0]: line
                   for line in context.splitlines() if line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)}
        self.assertEqual(sorted(notices), ["claimed", "pending", "sent-ambiguous"], context)
        for state, line in notices.items():
            self.assertIn(" report=" + reports[state] + " (", line)
            for word in ("required_action", "resume_command", "parent_next", "correction_command"):
                self.assertNotIn(word, line)

    def test_no_report_field_when_none_was_sealed_or_it_cannot_be_read(self):
        # Fail-open: no sealed primary, an unreadable envelope, a missing route file, or a path that
        # does not fit one line whole leaves the field out; the line and the expiry are as before.
        from dispatch_terminal_commit import terminal_slot
        cases = {}
        route_file, _report = self._sealed_report("att-noreport-none", envelope=False)
        cases["none"] = route_file
        route_file, _report = self._sealed_report("att-noreport-broken")
        (terminal_slot(self.root / "artifacts", "rt-" + "a" * 16, "att-noreport-broken")
         / "owner-envelope.json").write_text("{not json")
        cases["broken"] = route_file
        cases["no-route"] = str(self.root / "routes" / "missing.json")
        route_file, _report = self._sealed_report("att-noreport-long", name="d" * 120 + "/" + "d" * 120 + "/final_report.md")
        cases["long"] = route_file
        route_file, _report = self._sealed_report("att-noreport-space", name="final report.md")
        cases["space"] = route_file
        # The sealed file is gone, the sealed path is relative (it names an existing file from here),
        # or the envelope names another owner attempt.
        route_file, report = self._sealed_report("att-noreport-deleted")
        os.remove(report)
        cases["deleted"] = route_file
        for case, envelope in (("relative", lambda report: {"primary_path": os.path.relpath(report)}),
                               ("other-owner", lambda report: {"primary_path": report,
                                                               "owner_attempt_id": "att-someone-else"})):
            route_file, report = self._sealed_report("att-noreport-" + case)
            self.assertTrue(Path(os.path.relpath(report)).is_file())
            (terminal_slot(self.root / "artifacts", "rt-" + "a" * 16, "att-noreport-" + case)
             / "owner-envelope.json").write_text(json.dumps(envelope(report)))
            cases[case] = route_file
        records = {}
        for case, route_file in cases.items():
            _meta, records[case] = self._completion("att-noreport-" + case, route_file=route_file)
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        seen = []
        for _ in range(3):  # three notices per prompt at most
            seen += [line for line in self._prompt("sess-B").splitlines()
                     if line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)]
        self.assertEqual(len(seen), len(cases), seen)
        for line in seen:
            self.assertNotIn(" report=", line)
            self.assertTrue(line.endswith("(notice only; this session holds no task from it; "
                                          "you may tell the person in one line)"), line)
        for case, record in records.items():
            self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"), case)

    def test_a_gate_or_supervision_record_is_not_a_completion_to_replace(self):
        _meta, record = self._completion()
        receipt = {"kind": "human-gate", "route_id": "rt-" + "a" * 16, "gate": "spec",
                   "owner_attempt_id": "att-clear-owner", "artifact_path": "/x"}
        gate = PD.create(
            self.root, recipient_kind=self.CARRIER, recipient_key="sess-A",
            delivery_id="delivery-" + "c" * 32, session_generation="",
            session_generation_supported="0", attempt_ids=["att-clear-owner"],
            parent_attempt_id="att-clear-parent", route_id="rt-" + "a" * 16, route_node="execute",
            receipt=receipt, receipt_digest=PD._canonical_receipt_digest(receipt),
            row_revisions={"att-clear-owner": "revision-gate"})
        self._start("sess-A", "startup")
        self._start("sess-B", "clear")
        context = self._prompt("sess-B")
        self.assertEqual(sum(line.startswith(SWEEP.REPLACED_NOTICE_PREFIX)
                             for line in context.splitlines()), 1)
        self.assertEqual(PD.read(self.root, "sess-A", gate["delivery_id"])["state"], "pending")
        self.assertEqual(self._state(record), ("expired", "recipient-session-replaced"))


class OpenCodeRunnerDutyRecordTest(unittest.TestCase):
    """The resident runner's retained duty makes the record an OpenCode close missed.

    The plugin tick only delivers records that already exist, in the shape an
    older plugin process already sends (`recipients`, empty stdin); the duty
    retained for the execution is what runs the shared creator.
    """

    SID = "ses-opencode-runner-duty"
    SUCCESSOR = "ses-opencode-successor"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.attempt = "att-opencode-runner-duty"
        self.jobs.write_text(
            "t\topen\t/repo\t/wt\tchild\t"
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,worker_type=stage,unit=qa/test,"
            "launch_claimed=1,launch_outcome=never-launched,"
            "parent_completion_delivery=opencode-turn,"
            f"attempt_id={self.attempt},parent_sid={self.SID},harness=opencode\n")
        import dispatch_registry_cache
        dispatch_registry_cache.clear_cache()
        self.addCleanup(dispatch_registry_cache.clear_cache)

    def _close(self):
        import dispatch_contract
        self.assertTrue(dispatch_contract.close_attempt_row(self.jobs, self.attempt, "dead-exact-pid"))
        import dispatch_registry_cache
        dispatch_registry_cache.clear_cache()

    def _recipients(self, session=None):
        # The old plugin's call shape: no create field, stdin closed empty.
        output = io.StringIO()
        with mock.patch.object(SWEEP, "_state_roots", return_value=[self.root]), \
                mock.patch.object(sys, "stdin", io.StringIO("")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(SWEEP.main(["recipients", "--recipient-kind", "opencode-turn",
                                         "--session", session or self.SID]), 0)
        return json.loads(output.getvalue())

    def _records(self):
        return list((self.root / "pending-delivery").glob("*/*.json"))

    def _store(self):
        return peer_obligations.ObligationStore(self.root)

    def _duty(self):
        for duty in self._store().list():
            if (duty.get("intent") or {}).get("kind") == "registered-batch" \
                    and (duty.get("intent") or {}).get("identity", {}).get("attempt_id") == self.attempt:
                return duty
        return None

    def _resume(self, **patches):
        peer_steward = sys.modules.get("peer_steward") or _load(
            "peer_steward", HERE / "peer-steward.py")
        peer_steward._RETAINED_RECORD_MEMO.clear()
        duty = self._duty()
        self.assertIsNotNone(duty)
        with mock.patch("peer_address.presence", return_value="unknown"), patches.get("extra", contextlib.nullcontext()):
            peer_steward._resume_registered_obligation(duty, self._store())

    def test_the_old_plugin_tick_makes_no_record_and_reads_no_registry(self):
        import dispatch_registry_cache
        views = mock.patch.object(dispatch_registry_cache, "registry_view",
                                  wraps=dispatch_registry_cache.registry_view)
        with views as counted:
            first = self._recipients()
            steady = counted.call_count
            again = self._recipients()
        self.assertEqual(first["delivery_ids"], [])
        self.assertEqual(again["delivery_ids"], [])
        self.assertNotIn("creating", again)
        self.assertEqual(self._records(), [])
        # Nothing owed: the steady tick builds no registry view (the full read
        # a creation scan needs), exactly as before the creation ask existed.
        self.assertEqual(counted.call_count, steady)

    def test_activation_retains_the_duty_for_a_running_execution(self):
        self.assertIsNone(self._duty())
        SWEEP.activate(self.root, "opencode-turn", self.SID, request_recovery=False)
        self.assertIsNotNone(self._duty())

    def test_the_runner_duty_makes_an_approved_record_once_and_the_tick_delivers_it(self):
        SWEEP.activate(self.root, "opencode-turn", self.SID, request_recovery=False)
        self._close()
        self._resume()
        self.assertEqual(len(self._records()), 1)
        record = json.loads(self._records()[0].read_text(encoding="utf-8"))
        # A second runner pass makes no second record.
        self._resume()
        self.assertEqual(len(self._records()), 1)
        # The old-shape tick names the made record; the pending store's claim
        # takes it exactly once (a second claim is refused while leased).
        self.assertEqual(self._recipients()["delivery_ids"], [record["delivery_id"]])
        claimed = PD.claim(self.root, self.SID, record["delivery_id"],
                           claim_owner="sweep-carrier", lease_seconds=30, jobs=self.jobs)
        self.assertEqual(claimed["delivery_id"], record["delivery_id"])
        with self.assertRaises(PD.PendingDeliveryError):
            PD.claim(self.root, self.SID, record["delivery_id"],
                     claim_owner="second-carrier", lease_seconds=30, jobs=self.jobs)

    def test_an_unapproved_result_makes_no_record_until_it_is_admitted(self):
        import dispatch_completion_join as join
        SWEEP.activate(self.root, "opencode-turn", self.SID, request_recovery=False)
        self._close()
        with mock.patch.object(join, "owner_delivery_admission", return_value="pending"):
            self._resume()
        self.assertEqual(self._records(), [])
        self._resume()
        self.assertEqual(len(self._records()), 1)

    def test_a_successor_only_session_receives_the_record_made_for_its_predecessor(self):
        # The duty was retained at launch, addressed to the original session.
        # The original is then gone (no tick ever runs for it); only the
        # successor's runner pass and tick remain.
        import dispatch_seat_handover as handover
        SWEEP.activate(self.root, "opencode-turn", self.SID, request_recovery=False)
        self._close()
        with mock.patch.object(handover, "_effective", return_value=(self.SUCCESSOR, "opencode")):
            self._resume()
        self.assertEqual(len(self._records()), 1)
        record = json.loads(self._records()[0].read_text(encoding="utf-8"))
        bound = frozenset({self.attempt})
        with mock.patch.object(handover, "storage_recipients",
                               return_value=[(self.SUCCESSOR, None), (self.SID, bound)]):
            self.assertEqual(self._recipients(self.SUCCESSOR)["delivery_ids"],
                             [record["delivery_id"]])
        # Stored under the original session, claimed once from there.
        claimed = PD.claim(self.root, self.SID, record["delivery_id"],
                           claim_owner="successor-carrier", lease_seconds=30, jobs=self.jobs)
        self.assertEqual(claimed["delivery_id"], record["delivery_id"])
        with self.assertRaises(PD.PendingDeliveryError):
            PD.claim(self.root, self.SID, record["delivery_id"],
                     claim_owner="second-carrier", lease_seconds=30, jobs=self.jobs)


if __name__ == "__main__":
    unittest.main()
