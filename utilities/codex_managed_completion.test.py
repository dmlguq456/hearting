#!/usr/bin/env python3

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import functools
import importlib.util
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import threading
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock
from typing import Any
from split_module_fixture import patch_split


ROOT = Path(__file__).resolve().parents[1]
SIDECAR = ROOT / "utilities" / "codex-managed-completion.py"
PARENT = "att-parent"
SESSION = "thread-managed-parent"


def native_add_result(result):
    """A successful fake native add still executes the production boundary callback."""
    def send(*_args, **kwargs):
        # An exact existing queue item is observation, so the real API never
        # enters before_add on that branch (including allow_add=False).
        if not result.get("already_pending") and kwargs.get("before_add"):
            kwargs["before_add"]()
        return result
    return send


def load_completion_module():
    sys.path.insert(0, str(ROOT / "utilities"))
    spec = importlib.util.spec_from_file_location(
        "codex_managed_completion_unit", SIDECAR
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def watcher_record(module, root, delivery_id, receipt, *, carrier="codex-native-queue", epoch="1"):
    """Complete private store record for the existing gate/watcher fixtures."""
    pending = module.pending_delivery
    return pending.create(root, recipient_kind=carrier, recipient_key=SESSION,
        delivery_id=delivery_id, session_generation=epoch, session_generation_supported="1",
        attempt_ids=["att-owner"], parent_attempt_id="att-owner",
        route_id="rt-notice", route_node="execute", receipt=receipt,
        receipt_digest=pending._canonical_receipt_digest(receipt),
        row_revisions={"att-owner": str(receipt.get("sealed_batch_id", "batch-session"))})


def row(
    attempt_id: str,
    *,
    harness: str,
    status: str = "done",
    parent: str = PARENT,
) -> str:
    return (
        f"2026-07-27T00:00:00Z\t{status}\t/repo\t/wt\tchild\t"
        "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        f"attempt_id={attempt_id},parent_attempt_id={parent},"
        f"harness={harness},note=RAW_CHILD_SENTINEL\n"
    )


def session_row(attempt_id: str, *, harness: str) -> str:
    return (
        f"2026-07-27T00:00:00Z\tdone\t/repo\t/wt\tchild\t"
        "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
        "execution_surface=registered-headless,registered_worker=1,"
        "launch_claimed=1,launch_outcome=never-launched,"
        "parent_completion_delivery=codex-managed-gateway,"
        f"attempt_id={attempt_id},parent_sid={SESSION},harness={harness},"
        "note=RAW_SESSION_CHILD_SENTINEL\n"
    )


class ControlServer:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(1)
        self.request: dict[str, Any] | None = None
        self.called = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            data = bytearray()
            while b"\n" not in data:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                data.extend(chunk)
            if not data:
                connection.close()
                continue
            request = json.loads(bytes(data).split(b"\n", 1)[0])
            if request.get("op") == "status":
                response = {
                    "schema_version": 1, "status": "ready",
                    "capabilities": {"human_gate_delivery": {
                        "version": 1, "thread_id": SESSION, "epoch": 1,
                    }},
                }
            else:
                self.request = request
                self.called.set()
                response = {
                    "schema_version": 1,
                    "status": "accepted",
                    "delivery_id": "dlv-fixture",
                    "action": "start",
                    "replay": False,
                }
            connection.sendall(
                (json.dumps(response, separators=(",", ":")) + "\n").encode()
            )
            connection.close()
            if request.get("op") != "status":
                return

    def close(self) -> None:
        self.listener.close()
        self.thread.join(timeout=2)


def direct_latest_rows(jobs: Path, attempts: set[str]) -> dict:
    """The whole-file parse the observer used before the shared registry view."""
    latest = {}
    for line in jobs.read_text(encoding="utf-8", errors="replace").splitlines():
        fields = line.split("\t")
        if len(fields) != 6:
            continue
        metadata = dict(part.split("=", 1) for part in fields[5].split(",") if "=" in part)
        attempt_id = metadata.get("attempt_id", "")
        if attempt_id in attempts:
            latest[attempt_id] = (fields[1], metadata)
    return latest


class RegistryAttemptRowsTest(unittest.TestCase):
    """The observer's launch-claim and open-attempt checks read the shared view."""

    def setUp(self):
        import dispatch_registry_cache
        self.cache = dispatch_registry_cache
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.jobs = Path(self.temp.name) / "jobs.log"
        self.module = load_completion_module()
        self.cache.clear_cache()
        self.cache.reset_metrics()
        self.addCleanup(self.cache.clear_cache)

    def test_latest_rows_match_the_direct_text_parse_for_edge_shapes(self):
        attempts = {"att-a", "att-b", "att-c", "att-missing"}
        shapes = {
            "lf-partial-tail": (row("att-a", harness="codex", status="open") + "garbage\n"
                                + row("att-a", harness="codex", status="done")
                                + row("att-b", harness="claude", status="running")
                                + row("att-c", harness="codex", status="open").rstrip("\n")
                                ).encode("utf-8"),
            "cr-and-form-feed": (row("att-a", harness="codex", status="open").replace("\n", "\r\n")
                                 + row("att-b", harness="codex", status="open")
                                 .replace("note=", "note=x\x0cy,")
                                 + row("att-c", harness="codex", status="done")).encode("utf-8"),
            "invalid-utf8": (row("att-a", harness="codex", status="open").encode("utf-8")
                             + b"t\tdone\t/r\t/w\ts\tattempt_id=att-b,note=\xff\n"
                             + row("att-c", harness="codex", status="killed").encode("utf-8")),
            "empty": b"",
        }
        for name, data in shapes.items():
            with self.subTest(name):
                staged = self.jobs.with_name("jobs.staged")
                staged.write_bytes(data)
                os.replace(staged, self.jobs)
                expected = direct_latest_rows(self.jobs, attempts)
                actual = self.module._latest_attempt_rows(self.jobs, attempts)
                self.assertEqual(actual, expected)
                self.assertEqual(
                    self.module._any_attempt_open(self.jobs, {"att-a", "att-c"}),
                    any(expected.get(aid, ("open",))[0] in self.module.OPEN_STATES
                        for aid in ("att-a", "att-c")))
        self.assertTrue(self.module._any_attempt_open(self.jobs, {"att-missing"}))
        self.jobs.unlink()
        self.assertTrue(self.module._any_attempt_open(self.jobs, {"att-a"}))
        with self.assertRaises(OSError):
            self.module._latest_attempt_rows(self.jobs, {"att-a"})

    def test_unchanged_registry_is_not_reread_and_late_writes_are_seen(self):
        attempts = {"att-a", "att-b"}
        first = row("att-a", harness="codex", status="open")
        partial = row("att-b", harness="codex", status="open").rstrip("\n")
        with mock.patch.object(self.cache, "_SETTLED_NS", 0):
            self.jobs.write_text(first + partial, encoding="utf-8")
            for _ in range(4):
                latest = self.module._latest_attempt_rows(self.jobs, attempts)
                self.assertEqual(latest, direct_latest_rows(self.jobs, attempts))
                self.assertTrue(self.module._any_attempt_open(self.jobs, attempts))
            self.assertEqual(self.cache.metrics_snapshot()["content_reads"], 1)
            # A late writer completes the truncated row and closes att-a.
            with self.jobs.open("a", encoding="utf-8") as stream:
                stream.write(",late=1\n" + row("att-a", harness="codex", status="done"))
            latest = self.module._latest_attempt_rows(self.jobs, attempts)
            self.assertEqual(latest, direct_latest_rows(self.jobs, attempts))
            self.assertEqual(latest["att-a"][0], "done")
            self.assertEqual(latest["att-b"][1]["late"], "1")
            # Rotation: the old file moves away and a new registry takes its path.
            os.rename(self.jobs, self.jobs.with_name("jobs.log.1"))
            self.jobs.write_text(row("att-b", harness="codex", status="done"), encoding="utf-8")
            self.assertEqual(self.module._latest_attempt_rows(self.jobs, attempts),
                             direct_latest_rows(self.jobs, attempts))
            self.assertFalse(self.module._any_attempt_open(self.jobs, {"att-b"}))
            self.assertTrue(self.module._any_attempt_open(self.jobs, {"att-a"}))
        self.assertEqual(self.cache.metrics_snapshot()["content_reads"], 3)

    def _launch_args(self, timeout: float):
        return SimpleNamespace(parent_session_id=SESSION, launch_ready_timeout=timeout,
                               interval=0.05, queue_socket=None, jobs=self.jobs)

    def test_launch_claim_wait_reads_again_through_concurrent_appends(self):
        self.jobs.write_text(session_row("att-claimed", harness="codex"), encoding="utf-8")
        real_read = os.read
        # One stable read gives up after three changed attempts; a fourth makes
        # the second stable read retry once before it succeeds.
        appends = [4]

        def append_during_read(fd, size):
            first_chunk = os.lseek(fd, 0, os.SEEK_CUR) == 0
            data = real_read(fd, size)
            if (data and first_chunk and appends[0]
                    and os.readlink(f"/proc/self/fd/{fd}") == str(self.jobs)):
                appends[0] -= 1
                with self.jobs.open("a", encoding="utf-8") as stream:
                    stream.write(row(f"att-other-{appends[0]}", harness="codex"))
            return data

        with mock.patch.object(self.cache.os, "read", side_effect=append_during_read):
            self.module.wait_for_session_launch_claims(self._launch_args(5.0), {"att-claimed"})
        self.assertEqual(appends[0], 0)
        self.assertEqual(self.cache.metrics_snapshot()["content_reads"], 5)

    def test_launch_claim_wait_fails_at_once_only_for_a_missing_registry(self):
        started = time.monotonic()
        with self.assertRaises(self.module.CompletionError) as caught:
            self.module.wait_for_session_launch_claims(self._launch_args(30.0), {"att-claimed"})
        self.assertEqual(str(caught.exception), "registry-launch-read-failed")
        self.assertLess(time.monotonic() - started, 5.0)

        self.jobs.write_text(session_row("att-claimed", harness="codex"), encoding="utf-8")
        unstable = OSError(None, "could not read a stable registry generation")
        with mock.patch.object(self.cache, "_stable_read", side_effect=unstable) as reads:
            with self.assertRaises(self.module.CompletionError) as caught:
                self.module.wait_for_session_launch_claims(self._launch_args(0.3), {"att-claimed"})
        self.assertEqual(str(caught.exception), "launch-claim-timeout")
        self.assertGreater(reads.call_count, 1)


class ParentLifetimeStopTest(unittest.TestCase):
    def setUp(self):
        self.module = load_completion_module()
        self.binding = {"pid": 123, "pid_start": "456", "session_id": SESSION,
                        "pane": "w1:p9", "socket_path": "", "pid_namespace": "ns"}
        self.args = SimpleNamespace(parent_session_id=SESSION, thread_id=SESSION,
                                    parent_lifetime=dict(self.binding), jobs=Path("/jobs"))

    def test_capture_binds_one_native_tui_process_start(self):
        binding = {key: value for key, value in self.binding.items() if key != "pid_namespace"}
        with mock.patch("pane_ownership.codex_tui_process_bindings", return_value=[binding]), \
             patch_split(self.module, "process_namespace_identity", side_effect=["ns", "ns"]):
            self.assertEqual(self.module.capture_parent_lifetime(self.args), self.binding)

    def _unbound_args(self):
        return SimpleNamespace(parent_session_id=SESSION, thread_id=SESSION,
                               jobs=Path("/jobs"))

    def test_unbound_lifetime_without_session_tui_or_successor_ends_the_observer(self):
        args = self._unbound_args()
        with patch_split(self.module, "process_namespace_identity", return_value="ns"), \
             mock.patch("pane_ownership.codex_tui_processes_for_session", return_value=[]), \
             mock.patch.object(self.module, "_confirmed_parent_successor", return_value=""):
            self.assertEqual(self.module.parent_session_stop_reason(args, {"att-child"}),
                             self.module.PARENT_SESSION_ENDED)
        self.assertFalse(hasattr(args, "parent_lifetime"))

    def test_unbound_lifetime_binds_the_one_session_tui_and_keeps_observing(self):
        args = self._unbound_args()
        tui = {"pid": 77, "pid_start": "9", "session_id": SESSION}
        with patch_split(self.module, "process_namespace_identity", return_value="ns"), \
             mock.patch("pane_ownership.codex_tui_processes_for_session", return_value=[tui]):
            self.assertEqual(self.module.parent_session_stop_reason(args, {"att-child"}), "")
        self.assertEqual(args.parent_lifetime, {**tui, "pid_namespace": "ns"})

    def test_unbound_lifetime_stays_unknown_when_evidence_is_ambiguous_or_unreadable(self):
        tuis = [{"pid": 77, "pid_start": "9", "session_id": SESSION},
                {"pid": 78, "pid_start": "10", "session_id": SESSION}]
        for label, patches in {
            "two-tuis": dict(tui=mock.Mock(return_value=tuis), namespace="ns"),
            "lookup-error": dict(tui=mock.Mock(side_effect=OSError("proc")), namespace="ns"),
            "no-namespace": dict(tui=mock.Mock(side_effect=AssertionError("unused")),
                                 namespace=None),
        }.items():
            with self.subTest(label), \
                 patch_split(self.module, "process_namespace_identity",
                                   return_value=patches["namespace"]), \
                 mock.patch("pane_ownership.codex_tui_processes_for_session", patches["tui"]):
                args = self._unbound_args()
                self.assertEqual(
                    self.module.parent_session_stop_reason(args, {"att-child"}), "")

    def test_unbound_lifetime_with_unreadable_handover_evidence_keeps_the_duty(self):
        args = self._unbound_args()
        with patch_split(self.module, "process_namespace_identity", return_value="ns"), \
             mock.patch("pane_ownership.codex_tui_processes_for_session", return_value=[]), \
             mock.patch.object(self.module, "_confirmed_parent_successor",
                               side_effect=OSError("registry")):
            self.assertEqual(self.module.parent_session_stop_reason(args, {"att-child"}), "")

    def test_attempt_parent_without_session_never_uses_the_tui_judgement(self):
        args = SimpleNamespace(parent_session_id=None, jobs=Path("/jobs"))
        with mock.patch("pane_ownership.codex_tui_processes_for_session",
                        side_effect=AssertionError("attempt parents have no session")):
            self.assertEqual(self.module.parent_session_stop_reason(args, {"att-child"}), "")

    def test_confirmed_successor_asks_for_a_deliverable_recipient(self):
        args = self._unbound_args()
        with mock.patch.object(self.module.batch_obligations, "parent_successor",
                               return_value="successor") as ask:
            self.assertEqual(
                self.module._confirmed_parent_successor(args, {"att-child"}, current_session="x"),
                "successor")
        ask.assert_called_once_with(args.jobs, SESSION, {"att-child"}, current_session="x")

    def test_live_exact_parent_does_not_trigger_observer_exit(self):
        with patch_split(self.module, "process_namespace_identity", return_value="ns"), \
             mock.patch.object(self.module, "_parent_proc_state", return_value=("live", "456")), \
             mock.patch("pane_ownership._native_session", return_value=SESSION):
            self.assertEqual(self.module.parent_session_stop_reason(self.args, {"att-child"}), "")

    def test_proven_parent_exit_stops_only_without_a_bound_successor(self):
        with patch_split(self.module, "process_namespace_identity", return_value="ns"), \
             mock.patch.object(self.module, "_parent_proc_state", return_value=("gone", None)), \
             mock.patch("pane_ownership.codex_tui_processes_for_session", return_value=[]), \
             mock.patch.object(self.module, "_confirmed_parent_successor", return_value=""):
            self.assertEqual(self.module.parent_session_stop_reason(self.args, {"att-child"}),
                             self.module.PARENT_SESSION_ENDED)

    def test_confirmed_attempt_successor_keeps_the_obligation(self):
        with patch_split(self.module, "process_namespace_identity", return_value="ns"), \
             mock.patch.object(self.module, "_parent_proc_state", return_value=("gone", None)), \
             mock.patch("pane_ownership.codex_tui_processes_for_session", return_value=[]), \
             mock.patch.object(self.module, "_confirmed_parent_successor", return_value="successor"):
            self.assertEqual(self.module.parent_session_stop_reason(self.args, {"att-child"}), "")


class ReplacementAuthorityTest(unittest.TestCase):
    def test_requires_current_epoch_generation_and_exact_parent(self):
        from argparse import Namespace
        module = load_completion_module()
        args = Namespace(jobs=Path("/tmp/jobs.log"), parent_session_id="sid", control_socket=Path("/tmp/socket"),
                         gateway_epoch=7, binding_generation=3)
        metadata = {"dispatch_depth": "1", "parent_sid": "sid", "parent_completion_delivery": module.MANAGED_SESSION_PARENT_DELIVERY}
        status = {"status": "ready", "tui_connected": True, "thread_id": "sid", "epoch": 7, "binding_generation": 3}
        with mock.patch.object(module, "gateway_request", return_value=status):
            self.assertTrue(module.replacement_authority(args, args.jobs, "att-old", metadata))
            self.assertFalse(module.replacement_authority(args, args.jobs, "att-old", dict(metadata, parent_sid="foreign")))
            status["binding_generation"] = 4
            self.assertFalse(module.replacement_authority(args, args.jobs, "att-old", metadata))
            status["binding_generation"] = 3
            status["tui_connected"] = False
            self.assertFalse(module.replacement_authority(args, args.jobs, "att-old", metadata))


class ManagedCompletionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.jobs = self.base / "jobs.log"
        self.control_path = self.base / "control.sock"
        self.join = self.base / "fake_join.py"
        self.join_calls = self.base / "join-calls.log"
        self.join.write_text(
            """\
import json, sys, pathlib
pathlib.Path(__file__).with_name('join-calls.log').open('a').write('x\\n')
call_count = len(pathlib.Path(__file__).with_name('join-calls.log').read_text().splitlines())
mode = sys.argv[1]
if '--parent-session-id' in sys.argv:
    identity_key = 'parent_session_id'
    parent = sys.argv[sys.argv.index('--parent-session-id') + 1]
else:
    identity_key = 'parent_attempt_id'
    parent = sys.argv[sys.argv.index('--parent-attempt-id') + 1]
attempts = [sys.argv[i + 1] for i, value in enumerate(sys.argv) if value == '--attempt-id']
state = 'timeout' if mode == 'timeout' or (mode == 'timeout-once' and call_count == 1) else 'ready'
children = [
    {
        'attempt_id': attempt,
        'status': 'open' if state == 'timeout' or mode == 'terminal' else 'done',
        'readiness': 'ready' if state == 'ready' else 'pending',
        'reason': (
            'terminal-observed' if mode == 'terminal'
            else 'closure-blocked:completion-attempt-not-current' if mode == 'closure-blocked'
            else 'registry-closed' if state == 'ready'
            else 'process-alive'
        ),
        'required_action': (
            'complete-open' if state == 'timeout' or mode == 'terminal'
            else 'inspect-recovery' if mode == 'closure-blocked'
            else 'advance-completed'
        ),
        'slug': 'child',
    }
    for attempt in attempts
]
print(json.dumps({
    'schema_version': 2,
    'state': state,
    identity_key: parent,
    'children': children,
}))
raise SystemExit(3 if state == 'timeout' else 0)
""",
            encoding="utf-8",
        )
        self.addCleanup(self._stop_recovery_observers)

    def test_lost_observer_record_cannot_mutate_an_unknown_duty(self):
        import dispatch_batch_obligations as batch
        module = load_completion_module()

        self.jobs.parent.mkdir(parents=True, exist_ok=True)
        self.jobs.touch(exist_ok=True)
        args = SimpleNamespace(
            jobs=self.jobs, sealed_batch_id="sealed-observer-owner",
            parent_attempt_id=PARENT, parent_session_id=None,
            attempt_id=["att-observer-owner"], control_socket=None,
            queue_socket=None, thread_id=None, interval=1.0, timeout=30.0,
        )
        duty_id, _record = batch.create(args)
        lease_path = batch._root(self.jobs) / (duty_id + ".lease")
        fd = batch.acquire(self.jobs, duty_id)
        self.assertIsNotNone(fd)
        try:
            claimed = batch.update_for_observer(
                self.jobs, duty_id, fd, claim=True, reason="observing")
            self.assertIsNotNone(claimed)
            args.obligation_lock_fd = fd
            batch.update(self.jobs, duty_id, state="unknown",
                         observer={"pid": 1, "pid_start": "1"})
            before = batch.read(self.jobs, duty_id)
            with self.assertRaises(module.ObserverOwnershipLost):
                module._update_duty(args, duty_id, state="complete")
            self.assertEqual(batch.read(self.jobs, duty_id), before)
        finally:
            batch.release(fd, lease_path)

    def test_resumed_observer_without_parent_lifetime_uses_bounded_join_checkpoints(self):
        module = load_completion_module()
        args = SimpleNamespace(parent_lifetime=None, _resume_execution=True, jobs=self.jobs,
                               timeout=600.0, interval=1.0)
        with mock.patch.object(module, "run_join", return_value={"state": "timeout"}) as join:
            result = module._join_checkpoint(args, {"att-child"})
        self.assertEqual(result["state"], "timeout")
        bounded = join.call_args.args[0]
        self.assertEqual(bounded.timeout, module.JOIN_CHECKPOINT_SECONDS)
        self.assertEqual(bounded.interval, 1.0)
        self.assertEqual(args.timeout, 600.0)

    def fixture_env(self):
        """Sidecar subprocess env whose parent session has one live Codex TUI.

        A duty without a recorded TUI binding is judged by the session's live
        TUI, so subprocess fixtures that expect delivery need one to exist.
        """
        shim = self.base / "tui-shim"
        shim.mkdir(exist_ok=True)
        (shim / "sitecustomize.py").write_text(
            "import os, sys\n"
            f"sys.path.insert(0, {str(ROOT / 'utilities')!r})\n"
            "import pane_ownership\n"
            "def _tui(session_id, **kwargs):\n"
            "    return [{'pid': os.getppid(), 'pid_start': '1', 'session_id': session_id}]\n"
            "pane_ownership.codex_tui_processes_for_session = _tui\n",
            encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, (str(shim), env.get("PYTHONPATH", ""))))
        for key in list(env):
            if (key.startswith(("AGENT_DISPATCH_", "HERDR_"))
                    or key in {"AGENT_SESSION_ID", "AGENT_SESSION_ROLE",
                               "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID",
                               "OPENCODE_SESSION_ID", "OPENCODE_DISPATCH_SLUG"}):
                env.pop(key, None)
        return env

    def run_sidecar(self, command, **kwargs):
        kwargs.setdefault("env", self.fixture_env())
        return subprocess.run(command, **kwargs)

    def popen_sidecar(self, command, **kwargs):
        kwargs.setdefault("env", self.fixture_env())
        return subprocess.Popen(command, **kwargs)

    def _stop_recovery_observers(self):
        root = self.jobs.parent / "supervisor-state" / "obligations"
        if not root.is_dir():
            return
        for path in root.glob("batch-*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                observer = record.get("observer") or {}
                pid = int(observer.get("pid"))
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\\0", b" ")
                if (str(SIDECAR).encode() not in cmdline
                        or record.get("id", "").encode() not in cmdline):
                    continue
                os.kill(pid, 15)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.02)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue

    def command(
        self,
        attempts: list[str],
        *,
        mode: str = "ready",
        batch: str = "batch-1",
        timeout: str = "0.1",
    ) -> list[str]:
        command = [
            sys.executable,
            str(SIDECAR),
            "--control-socket",
            str(self.control_path),
            "--jobs",
            str(self.jobs),
            "--parent-attempt-id",
            PARENT,
            "--sealed-batch-id",
            batch,
            "--interval",
            "0.01",
            "--timeout",
            timeout,
            "--join-command",
            f"{sys.executable} {self.join} {mode}",
        ]
        for attempt in attempts:
            command += ["--attempt-id", attempt]
        return command

    def session_command(
        self,
        attempts: list[str],
        *,
        retry_window: float = 0.0,
        launch_ready_timeout: float = 1.0,
    ) -> list[str]:
        command = [
            sys.executable,
            str(SIDECAR),
            "--control-socket",
            str(self.control_path),
            "--jobs",
            str(self.jobs),
            "--parent-session-id",
            SESSION,
            "--thread-id",
            SESSION,
            "--sealed-batch-id",
            "batch-session",
            "--interval",
            "0.01",
            "--timeout",
            "0.1",
            "--launch-ready-timeout",
            str(launch_ready_timeout),
            "--delivery-retry-window",
            str(retry_window),
            "--delivery-retry-interval",
            "0.02",
            "--join-command",
            f"{sys.executable} {self.join} ready",
        ]
        for attempt in attempts:
            command += ["--attempt-id", attempt]
        return command

    def test_human_gate_watcher_rechecks_exact_batch_and_uses_gateway_identity(self) -> None:
        module = load_completion_module()
        self.jobs.write_text("fixture\n", encoding="utf-8")
        record_path = self.base / "delivery.json"
        receipt = {
            "kind": "human-gate", "owner_attempt_id": "att-owner",
            "sealed_batch_id": "batch-session",
        }
        record = watcher_record(module, self.jobs.parent, "delivery-pending", receipt,
                                carrier="codex-managed-gateway", epoch="9")
        record_path = module.pending_delivery.record_path(self.jobs.parent, SESSION, record["delivery_id"])
        args = type("Args", (), {
            "jobs": self.jobs, "parent_session_id": SESSION,
            "sealed_batch_id": "batch-session", "control_socket": self.control_path,
            "interval": 0.01,
        })()
        watcher = module.HumanGateWatcher(
            args, {"att-owner"}, {"epoch": 9}
        )
        with mock.patch.object(module.human_gate_receipt, "validate_pending_record") as validate, \
             mock.patch.object(module, "queue_target", return_value=SESSION), \
             mock.patch.object(module, "negotiate_human_gate", return_value={"epoch": 9}), \
             mock.patch.object(module.human_gate_receipt, "gateway_delivery_id",
                               return_value="hg-dlv-exact"), \
             mock.patch.object(module.pending_delivery, "ack_received", wraps=module.pending_delivery.ack_received) as ack, \
             mock.patch.object(module, "gateway_request",
                               return_value={"schema_version": 1, "status": "accepted"}) as send:
            watcher._one(record_path)
        self.assertEqual(validate.call_count, 2)
        for call in validate.call_args_list:
            self.assertEqual(call.kwargs["expected_attempts"], {"att-owner"})
            self.assertEqual(call.kwargs["expected_epoch"], 9)
            self.assertEqual(call.kwargs["expected_sealed_batch_id"], "batch-session")
        self.assertEqual(send.call_args.args[1]["delivery_id"], "hg-dlv-exact")
        ack.assert_called_once_with(
            self.jobs.parent, SESSION, "delivery-pending", acked_by=watcher.owner,
            expected_identity=module.pending_delivery.received_ack_identity(record, SESSION, "delivery-pending")
        )

    def test_watcher_error_diagnostics_are_bounded(self) -> None:
        module = load_completion_module()
        args = type("Args", (), {"jobs": self.jobs, "parent_session_id": SESSION,
                                  "interval": 0.01})()
        watcher = module.HumanGateWatcher(args, {PARENT}, {"epoch": 1})
        for index in range(100):
            watcher._record_error(f"malformed-{index}")
        self.assertLessEqual(len(watcher.errors), 32)
        self.assertEqual(watcher.error_count_total, 100)
        self.assertLessEqual(len(watcher.error_counts), 64)
        self.assertEqual(sum(watcher.error_counts.values()), 100)

    def test_codex_and_claude_children_share_one_bounded_receipt(self) -> None:
        attempts = ["att-codex", "att-claude"]
        self.jobs.write_text(
            row(attempts[0], harness="codex")
            + row(attempts[1], harness="claude"),
            encoding="utf-8",
        )
        server = ControlServer(self.control_path)
        self.addCleanup(server.close)
        result = self.run_sidecar(
            self.command(attempts),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(server.called.wait(2))
        assert server.request is not None
        children = server.request["receipt"]["children"]
        self.assertEqual(server.request["receipt"]["schema_version"], 2)
        self.assertEqual(server.request["receipt"]["job_registry"], str(self.jobs))
        self.assertEqual(
            {child["harness"] for child in children},
            {"codex", "claude"},
        )
        self.assertEqual(
            {child["required_action"] for child in children},
            {"inspect-done-failure"},
        )
        self.assertEqual(
            {child["delivery_classification"] for child in children},
            {"attention"},
        )
        timing = server.request["receipt"]["delivery_timing"]
        self.assertEqual(timing["delivery_timing_schema_version"], 1)
        self.assertIsInstance(timing["last_child_terminal_ns"], int)
        self.assertIsInstance(timing["join_completed_ns"], int)
        self.assertEqual(
            set(timing),
            {
                "delivery_timing_schema_version",
                "last_child_terminal_ns",
                "join_completed_ns",
                "same_thread_resume_ns",
                "exact_harvest_ns",
                "next_stage_start_ns",
                "final_report_marker_ns",
                "owner_terminal_envelope_ns",
            },
        )
        encoded = json.dumps(server.request)
        self.assertNotIn("RAW_CHILD_SENTINEL", encoded)
        self.assertLessEqual(
            len(
                json.dumps(
                    server.request["receipt"],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ),
            2048,
        )

    def test_symlinked_registry_is_rejected_before_gateway(self) -> None:
        target = self.base / "real-jobs.log"
        target.write_text(row("att-one", harness="codex"), encoding="utf-8")
        self.jobs.symlink_to(target)
        result = self.run_sidecar(
            self.command(["att-one"]),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 65)
        self.assertIn("jobs-path-invalid", result.stdout)
        self.assertFalse(self.control_path.exists())

    def test_timeout_retains_completion_carrier_without_terminal_delivery(self) -> None:
        attempts = ["att-a", "att-b"]
        self.jobs.write_text(row(attempts[0], harness="codex", status="open")
                             + row(attempts[1], harness="claude", status="open"), encoding="utf-8")
        before = self.jobs.read_bytes()
        # `--timeout` also seeds the sidecar's own unfinishable-watch deadline
        # (item 8) now, distinct from an ordinary per-join timeout the fake
        # join script below ignores entirely (it always returns immediately)
        # -- a large value here keeps this within-process-lifetime assertion
        # meaningful instead of exercising the deadline this test is not
        # about (see test_sidecar_stops_at_own_deadline for that).
        process = self.popen_sidecar(self.command(attempts, mode="timeout", timeout="30"),
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            time.sleep(0.7)
            self.assertIsNone(process.poll())
            self.assertEqual(self.jobs.read_bytes(), before)
            self.assertFalse(self.control_path.exists())
        finally:
            process.terminate()
            out, err = process.communicate(timeout=5)
        self.assertNotIn('"status": "delivered"', out)

    def test_sidecar_stops_at_own_deadline(self) -> None:
        # plan.md item 8, defect (3): `--timeout` is now also the sidecar's
        # own unfinishable-watch deadline -- a join that never settles must
        # not keep this process running forever, unlike the ordinary
        # "keeps retaining the completion carrier" case above.
        attempts = ["att-a", "att-b"]
        self.jobs.write_text(row(attempts[0], harness="codex", status="open")
                             + row(attempts[1], harness="claude", status="open"), encoding="utf-8")
        result = self.run_sidecar(
            self.command(attempts, mode="timeout", timeout="0.05"),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "retryable")
        self.assertEqual(payload["reason"], "watch-deadline")
        # No gateway was ever contacted -- the deadline path returns before
        # `normalize_receipt`/`deliver_with_retry` run at all.
        self.assertFalse(self.control_path.exists())

    def test_sidecar_stops_when_receiver_gone_and_rows_terminal(self) -> None:
        # plan.md item 8, defect (4): the gateway is unreachable (ENOENT --
        # no server was ever started at this control-socket path) and every
        # monitored attempt is already terminal, so the sidecar gives up on
        # the very first join timeout instead of waiting out its own
        # deadline (deliberately set far larger than this test's runtime).
        attempts = ["att-a", "att-b"]
        self.jobs.write_text(row(attempts[0], harness="codex", status="done")
                             + row(attempts[1], harness="claude", status="done"), encoding="utf-8")
        result = self.run_sidecar(
            self.command(attempts, mode="timeout", timeout="30"),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "retryable")
        self.assertEqual(payload["reason"], "receiver-unavailable")

    def test_late_batch_completion_resumes_same_join_and_delivers_after_deadline(self) -> None:
        self.jobs.write_text(row("att-late", harness="codex", status="open"), encoding="utf-8")
        server = ControlServer(self.control_path)
        self.addCleanup(server.close)
        initial = self.run_sidecar(
            self.command(["att-late"], mode="timeout-once", timeout="0"),
            text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(initial.returncode, 75, initial.stdout + initial.stderr)
        self.assertEqual(json.loads(initial.stdout)["reason"], "watch-deadline")
        self.assertTrue(server.called.wait(5), "recovered batch was not delivered")
        self.assertEqual(server.request["op"], "deliver")
        self.assertEqual(server.request["sealed_batch_id"], "batch-1")
        self.assertEqual(self.join_calls.read_text(encoding="utf-8").count("x\n"), 2)

        import dispatch_batch_obligations as obligations
        records = list((self.base / "supervisor-state" / "obligations").glob("batch-*.json"))
        self.assertEqual(len(records), 1)
        deadline = time.monotonic() + 5
        duty = obligations.read(self.jobs, records[0].stem)
        while duty["state"] != "complete" and time.monotonic() < deadline:
            time.sleep(0.02)
            duty = obligations.read(self.jobs, records[0].stem)
        self.assertEqual(duty["state"], "complete")
        self.assertEqual(duty["delivery"], "accepted")
        self.assertEqual(duty["outcome"]["state"], "ready")
        self.assertEqual(duty["effective_attempts"], ["att-late"])

        rescanned = self.run_sidecar(
            [sys.executable, str(SIDECAR), "--ensure-obligations", "--jobs", str(self.jobs)],
            text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(rescanned.returncode, 0, rescanned.stdout + rescanned.stderr)
        self.assertEqual(json.loads(rescanned.stdout)["resumed"], 0)
        self.assertEqual(self.join_calls.read_text(encoding="utf-8").count("x\n"), 2)

    def test_sidecar_delivers_closure_blocked_receipt_once_without_relaunching_join(self) -> None:
        # item 8, unfinishable-watch: when the join itself already returns a
        # typed ready receipt for a proven-permanent block (closure-blocked),
        # the sidecar must deliver it on the very first join call and exit --
        # not wait out its own --timeout deadline (set far larger than this
        # test's runtime) or call the join a second time.
        attempts = ["att-a"]
        self.jobs.write_text(row(attempts[0], harness="codex", status="done"), encoding="utf-8")
        server = ControlServer(self.control_path)
        self.addCleanup(server.close)
        result = self.run_sidecar(
            self.command(attempts, mode="closure-blocked", timeout="30"),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "accepted")
        self.assertTrue(server.called.wait(2))
        assert server.request is not None
        child = server.request["receipt"]["children"][0]
        self.assertEqual(child["reason"], "closure-blocked:completion-attempt-not-current")
        self.assertEqual(child["required_action"], "inspect-recovery")
        self.assertEqual(
            self.join_calls.read_text(encoding="utf-8").count("x\n"), 1,
        )

    def test_terminal_observed_open_child_keeps_actionable_status(self) -> None:
        self.jobs.write_text(
            row("att-terminal", harness="codex", status="open"),
            encoding="utf-8",
        )
        server = ControlServer(self.control_path)
        self.addCleanup(server.close)
        result = self.run_sidecar(
            self.command(["att-terminal"], mode="terminal"),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(server.called.wait(2))
        assert server.request is not None
        child = server.request["receipt"]["children"][0]
        self.assertEqual(child["status"], "open")
        self.assertEqual(child["reason"], "terminal-failure-or-unclosed")
        self.assertEqual(child["required_action"], "complete-open")

    def test_foreign_or_missing_attempt_fails_before_gateway(self) -> None:
        self.jobs.write_text(
            row("att-current", harness="codex")
            + row(
                "att-foreign",
                harness="claude",
                parent="att-foreign-parent",
            ),
            encoding="utf-8",
        )
        result = self.run_sidecar(
            self.command(["att-current", "att-foreign"]),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 65)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "rejected")
        self.assertFalse(self.control_path.exists())

    def test_duplicate_attempt_argument_fails_closed(self) -> None:
        self.jobs.write_text(
            row("att-one", harness="codex"), encoding="utf-8"
        )
        result = self.run_sidecar(
            self.command(["att-one", "att-one"]),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 65)
        self.assertIn("attempt-set-invalid", result.stdout)

    def test_direct_managed_sibling_children_use_hashed_parent(self) -> None:
        attempts = ["att-direct-codex", "att-direct-claude", "att-direct-opencode"]
        self.jobs.write_text(
            session_row(attempts[0], harness="codex")
            + session_row(attempts[1], harness="claude")
            + session_row(attempts[2], harness="opencode"),
            encoding="utf-8",
        )
        server = ControlServer(self.control_path)
        self.addCleanup(server.close)
        result = self.run_sidecar(
            self.session_command(attempts),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(server.called.wait(2))
        assert server.request is not None
        self.assertEqual(server.request["thread_id"], SESSION)
        self.assertTrue(
            server.request["parent_attempt_id"].startswith("parent-session-")
        )
        encoded = json.dumps(server.request)
        self.assertNotIn("RAW_SESSION_CHILD_SENTINEL", encoded)
        self.assertEqual(
            {child["harness"] for child in server.request["receipt"]["children"]},
            {"codex", "claude", "opencode"},
        )

    def test_retryable_disconnect_reconnect_sends_once_after_server_appears(self) -> None:
        self.jobs.write_text(
            session_row("att-reconnect", harness="codex"),
            encoding="utf-8",
        )
        holder: dict[str, ControlServer] = {}

        def delayed_server() -> None:
            import time
            time.sleep(0.08)
            holder["server"] = ControlServer(self.control_path)

        thread = threading.Thread(target=delayed_server)
        thread.start()
        result = self.run_sidecar(
            self.session_command(["att-reconnect"], retry_window=1.0),
            text=True,
            capture_output=True,
            timeout=5,
        )
        thread.join(timeout=2)
        server = holder["server"]
        self.addCleanup(server.close)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(server.called.wait(2))
        self.assertEqual(server.request["sealed_batch_id"], "batch-session")

    def test_prelaunched_sidecar_waits_for_atomic_worker_claim(self) -> None:
        unclaimed = session_row("att-prelaunch", harness="codex").replace(
            "\tdone\t", "\topen\t"
        ).replace(
            "launch_claimed=1,launch_outcome=never-launched,",
            "launch_claimed=0,",
        )
        claimed = unclaimed.replace("launch_claimed=0", "launch_claimed=1")
        self.jobs.write_text(unclaimed, encoding="utf-8")
        server = ControlServer(self.control_path)
        self.addCleanup(server.close)

        def claim_worker() -> None:
            import time
            time.sleep(0.08)
            self.jobs.write_text(claimed, encoding="utf-8")

        thread = threading.Thread(target=claim_worker)
        thread.start()
        result = self.run_sidecar(
            self.session_command(["att-prelaunch"]),
            text=True,
            capture_output=True,
            timeout=5,
        )
        thread.join(timeout=2)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(server.called.wait(2))

    def test_never_launched_registration_fails_before_gateway(self) -> None:
        never_launched = session_row(
            "att-never-launched", harness="claude"
        ).replace("launch_claimed=1", "launch_claimed=0")
        self.jobs.write_text(never_launched, encoding="utf-8")
        result = self.run_sidecar(
            self.session_command(
                ["att-never-launched"], launch_ready_timeout=0.1
            ),
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 65)
        self.assertIn("registered-child-never-launched", result.stdout)
        self.assertFalse(self.control_path.exists())


class OneSidedCachedReceiptPathTest(unittest.TestCase):
    """Normal writer/cache/consumer path for one-sided canonical receipt fields."""

    def test_terminal_writer_and_cached_outcome_reach_the_real_classifier_and_queue(self):
        import dispatch_batch_obligations as batch
        import dispatch_completion_join as join
        import dispatch_contract as contract

        module = load_completion_module()
        session_id = SESSION
        delivery_parent = "parent-session-" + hashlib.sha256(session_id.encode()).hexdigest()

        class QueueSession:
            def __init__(self, *_args, **_kwargs):
                pass

            def close(self):
                pass

        def rpc(_path, method, _params, **_kwargs):
            if method == "thread/read":
                return {"thread": {"id": session_id, "cwd": "/repo"}}
            if method == "thread/queue/list":
                return {"items": []}
            if method == "thread/turns/list":
                return {"turns": []}
            return {}

        for cache_shape in ("normal", "hand-edited-missing-required-action"):
            with self.subTest(cache_shape=cache_shape), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                jobs = base / "jobs.log"
                attempt = "att-receipt-normal" if cache_shape == "normal" else "att-receipt-edited"
                metadata = ",".join((
                    "attempt_schema_version=2", "dispatch_depth=1", "transport=headless",
                    "execution_surface=registered-headless", "registered_worker=1",
                    "fallback_hop=same-harness-headless", "worker_type=stage", "unit=qa/test",
                    "launch_claimed=1", "launch_outcome=never-launched",
                    "parent_completion_delivery=codex-native-queue", f"attempt_id={attempt}",
                    f"parent_sid={session_id}", "harness=codex", "failure_class=pass",
                ))
                jobs.write_text(f"t\topen\t/repo\t/wt\tfixture\t{metadata}\n", encoding="utf-8")

                # The production terminal writer stamps the receipt; the production
                # materializer seals its pending ledger record.
                self.assertTrue(contract.close_attempt_row(jobs, attempt, "completed-marker"))
                record_path = join.materialize_after_terminal_close(jobs, attempt)
                self.assertIsNotNone(record_path)
                writer_receipt = json.loads(record_path.read_text(encoding="utf-8"))["receipt"]
                writer_child = writer_receipt["children"][0]
                self.assertNotIn("reason", writer_child)  # documented success-writer legacy shape
                self.assertEqual((writer_receipt["job_registry"], writer_receipt["parent_attempt_id"]),
                                 ("", ""))

                raw = {"schema_version": 2, "state": "ready", "parent_session_id": session_id,
                       "children": [{"attempt_id": attempt, "status": "done", "readiness": "ready",
                                     "reason": "registry-closed",
                                     "required_action": "advance-completed"}]}
                normalized = module.normalize_receipt(
                    raw, jobs=jobs, parent_attempt_id=None, parent_session_id=session_id,
                    delivery_parent_id=delivery_parent, attempts={attempt},
                    parent_completion_delivery="codex-native-queue")
                self.assertIn("required_action", normalized["children"][0])
                self.assertIn("harness", normalized["children"][0])
                cached = json.loads(json.dumps(normalized))
                if cache_shape == "hand-edited-missing-required-action":
                    # The normalizer rejects this shape. Persisting it below
                    # models direct cache editing, not a supported writer.
                    cached["children"][0].pop("required_action")
                    self.assertIn("required_action", normalized["children"][0])

                args = SimpleNamespace(
                    jobs=jobs, attempt_id=[attempt], sealed_batch_id="batch-" + "a" * 32,
                    parent_attempt_id=None, parent_session_id=session_id, thread_id=session_id,
                    queue_socket=base / "queue.sock", control_socket=None, timeout=0.06,
                    delivery_retry_interval=0.05, parent_lifetime=None,
                )
                duty_id, _record = batch.create(args)
                args._obligation_id = duty_id
                batch.update(jobs, duty_id, state="delivery-pending", reason="result-settled",
                             outcome=cached, effective_attempts=[attempt])

                classification = join.cached_batch_delivery_state(
                    jobs, {attempt}, recipient_sid=session_id, parent_attempt_id=delivery_parent,
                    parent_completion_delivery="codex-native-queue", cached=cached)
                self.assertEqual(classification, "current")

                # Exercise _execute_once and native queue message construction;
                # only its external socket/session and enqueue boundary are stubbed.
                with mock.patch.object(module.codex_queue_delivery, "DeliverySession",
                                       side_effect=QueueSession), \
                     mock.patch("pane_ownership.codex_tui_processes_for_session",
                                return_value=[{"pid": os.getpid(), "pid_start": "1",
                                               "session_id": session_id}]), \
                     mock.patch.object(module.codex_queue_delivery, "_rpc", side_effect=rpc), \
                     mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                       side_effect=native_add_result({"status": "queued", "queued_submission_id": "q-1",
                                                     "already_pending": False,
                                                     "started_after_interrupt": False})) as send:
                    if cache_shape == "hand-edited-missing-required-action":
                        with self.assertRaises(KeyError):
                            module._execute_once(args)
                        send.assert_not_called()
                        continue
                    result, code = module._execute_once(args)

                self.assertIn((result["status"], code),
                              (("sent-ambiguous", 74), ("retryable", 75)))
                self.assertEqual(send.call_count, 1)
                delivered = json.loads(send.call_args.kwargs["message"].split("\n", 2)[1])
                delivered_child = delivered["children"][0]
                self.assertEqual(delivered_child["reason"], "registry-closed")
                self.assertEqual(delivered_child["required_action"], "advance-completed")
                self.assertEqual(delivered_child["harness"], "codex")


class NormalizeReceiptStageAdvanceNegotiationTest(unittest.TestCase):
    """SD-110 A-18: an un-negotiated (default) call to `normalize_receipt`
    takes the literal, unmodified v2 path -- golden-byte identical to the
    pre-SD-110 receipt."""

    def setUp(self):
        self.module = load_completion_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.jobs = Path(self.temp.name) / "jobs.tsv"
        self.jobs.write_text(row("att-child", harness="codex"), encoding="utf-8")

    def _raw_receipt(self):
        return {
            "schema_version": 2,
            "state": "ready",
            "parent_attempt_id": PARENT,
            "children": [
                {
                    "attempt_id": "att-child",
                    "status": "done",
                    "readiness": "ready",
                    "reason": "registry-closed",
                    "required_action": "advance-completed",
                }
            ],
        }

    def _normalize(self, **extra):
        return self.module.normalize_receipt(
            self._raw_receipt(),
            jobs=self.jobs,
            parent_attempt_id=PARENT,
            parent_session_id=None,
            delivery_parent_id=PARENT,
            attempts={"att-child"},
            **extra,
        )

    def test_forged_ready_deferred_child_is_rejected(self):
        receipt = self._raw_receipt()
        receipt["children"][0].update(
            {
                "readiness": "ready",
                "reason": "completion-deferred",
                "required_action": "complete-deferred",
            }
        )
        with self.assertRaisesRegex(
            self.module.CompletionError, "join-receipt-child-contract-invalid"
        ):
            self.module.normalize_receipt(
                receipt,
                jobs=self.jobs,
                parent_attempt_id=PARENT,
                parent_session_id=None,
                delivery_parent_id=PARENT,
                attempts={"att-child"},
            )

    def test_normalize_preserves_deferred_and_rejects_ordinary_projection_errors(self):
        with mock.patch.object(self.module, "wait_for_delivery_projection", side_effect=self.module.CompletionDeferred("termination-pending")):
            with self.assertRaises(self.module.CompletionDeferred):
                self._normalize()
        with mock.patch.object(self.module, "wait_for_delivery_projection", side_effect=self.module.JoinContractError("malformed")):
            with self.assertRaisesRegex(self.module.CompletionError, "delivery-classification-failed"):
                self._normalize()

    def test_deferred_observer_retains_duty_and_resumed_window_without_delivery(self):
        from types import SimpleNamespace
        import dispatch_supervision
        for resume in (False, True):
            with self.subTest(resume=resume):
                args = SimpleNamespace(parent_attempt_id=PARENT, parent_session_id=None, thread_id=None,
                    attempt_id=["att-child"], jobs=self.jobs, control_socket=Path(self.temp.name) / "control.sock",
                    queue_socket=None, timeout=0,
                    _resume_execution=resume, _obligation_id="existing-duty")
                now = [100.0]
                def pause(seconds):
                    now[0] += seconds
                with mock.patch.object(self.module, "wait_for_session_launch_claims"), \
                     mock.patch.object(self.module, "run_join", return_value=self._raw_receipt()) as join, \
                     mock.patch("dispatch_replacement.advance_batch", return_value=({"att-child"}, [], [])), \
                     mock.patch("dispatch_replacement.adopt_receipt", return_value=({"att-child"}, set())), \
                     mock.patch.object(self.module, "normalize_receipt", side_effect=self.module.CompletionDeferred("termination-pending")), \
                     mock.patch.object(self.module, "_receiver_unavailable_reason", return_value=""), \
                     mock.patch.object(self.module.batch_obligations, "read", return_value={"outcome": None}), \
                     mock.patch.object(self.module.batch_obligations, "update") as update, \
                     mock.patch.object(dispatch_supervision, "materialize", return_value=[]), \
                     mock.patch.object(self.module.time, "monotonic", side_effect=lambda: now[0]), \
                     mock.patch.object(self.module.time, "sleep", side_effect=pause) as sleep, \
                     mock.patch.object(self.module, "deliver_to_native_queue") as deliver:
                    result, code = self.module._execute_once(args)
                self.assertEqual((code, result["reason"]), (75, "termination-pending"))
                join.assert_called_once()
                deliver.assert_not_called()
                self.assertEqual(update.call_args.kwargs["outcome"], None)
                self.assertEqual(update.call_args.kwargs["delivery"], "pending")
                if resume:
                    sleep.assert_called_once_with(30.0)
                else:
                    sleep.assert_not_called()

    def test_exact_native_ack_is_recovered_before_join(self):
        module = self.module
        recovered = {"schema_version": 2, "state": "ready", "parent_attempt_id": "parent-session-x",
                     "job_registry": str(self.jobs), "children": []}
        args = SimpleNamespace(control_socket=None, queue_socket=Path("/tmp/codex.sock"),
            jobs=self.jobs, parent_attempt_id=None, parent_session_id=SESSION, thread_id=SESSION,
            attempt_id=["att-child"], timeout=0, _obligation_id="duty-exact", _resume_execution=False)
        current = {"outcome": None, "effective_attempts": ["att-child"]}
        with mock.patch.object(module.batch_obligations, "read",
                               side_effect=[current, current, {"outcome": recovered}]), \
             mock.patch.object(module.batch_obligations, "update") as update, \
             mock.patch("dispatch_completion_join.recover_acknowledged_batch_outcome",
                        return_value=recovered) as recover, \
             mock.patch("dispatch_completion_join.cached_batch_delivery_state",
                        return_value="current"), \
             mock.patch.object(module, "wait_for_session_launch_claims", side_effect=AssertionError("must not join")), \
             mock.patch.object(module, "parent_session_stop_reason", return_value=""), \
             mock.patch.object(module, "_observer_ownership_lost", return_value=False), \
             mock.patch.object(module, "deliver_to_native_queue", return_value={"status": "accepted"}) as deliver:
            result, code = module._execute_once(args)
        self.assertEqual((code, result["status"]), (0, "accepted"))
        recover.assert_called_once()
        update.assert_called_once()
        self.assertEqual(update.call_args.kwargs["outcome"], recovered)
        deliver.assert_called_once_with(args, recovered, {"att-child"}, stop_check=mock.ANY)

    def test_cached_outcome_with_changed_exact_identity_is_not_resent(self):
        module = self.module
        cached = {"schema_version": 2, "state": "ready", "parent_attempt_id": "parent-session-x",
                  "job_registry": str(self.jobs), "children": []}
        args = SimpleNamespace(control_socket=None, queue_socket=Path("/tmp/codex.sock"),
            jobs=self.jobs, parent_attempt_id=None, parent_session_id=SESSION, thread_id=SESSION,
            attempt_id=["att-child"], timeout=0, _obligation_id="duty-stale", _resume_execution=True)
        with mock.patch.object(module.batch_obligations, "read", return_value={
                "outcome": cached, "effective_attempts": ["att-child"]}), \
             mock.patch.object(module.batch_obligations, "update") as update, \
             mock.patch("dispatch_completion_join.cached_batch_delivery_state",
                        return_value="changed") as classify, \
             mock.patch.object(module, "wait_for_session_launch_claims",
                               side_effect=AssertionError("stale outcome must not join")), \
             mock.patch.object(module, "deliver_to_native_queue") as deliver:
            result, code = module._execute_once(args)
        self.assertEqual((code, result["status"], result["reason"]),
                         (75, "retryable", "cached-outcome-identity-unavailable"))
        self.assertNotIn("outcome", update.call_args.kwargs)
        self.assertEqual(update.call_args.kwargs["reason"], "cached-outcome-identity-unavailable")
        self.assertIs(classify.call_args.kwargs["cached"], cached)
        deliver.assert_not_called()

    @staticmethod
    def _without_live_timing(value):
        # `delivery_timing` embeds `time.monotonic_ns()` observed at call
        # time, so two independent calls legitimately differ there. The
        # byte-identity claim under test is about `schema_version` and the
        # `stage_advance` key, not wall-clock timing -- mask it out.
        masked = dict(value)
        masked["delivery_timing"] = "MASKED"
        return masked

    def test_attention_cannot_borrow_failure_from_another_batch(self):
        self.jobs.write_text(self.jobs.read_text() + row("att-foreign", harness="codex"))
        receipt = self._raw_receipt()
        receipt["replacement_attention"] = [{"source_attempt_id": "att-foreign", "state": "needs-attention",
            "node": "__owner__", "reason": "replacement-input-unproven"}]
        with self.assertRaisesRegex(ValueError, "replacement-attention-scope"):
            self.module.normalize_receipt(receipt, jobs=self.jobs, parent_attempt_id=PARENT,
                parent_session_id=None, delivery_parent_id=PARENT, attempts={"att-child"})

    def test_default_call_is_byte_identical_to_pre_sd110(self):
        normalized = self._normalize()
        golden = json.dumps(self._without_live_timing(normalized), sort_keys=True)
        negotiated_but_recordless = self._normalize(accept_stage_advance=True)
        self.assertEqual(normalized["schema_version"], 2)
        self.assertNotIn("stage_advance", normalized)
        self.assertEqual(
            json.dumps(
                self._without_live_timing(negotiated_but_recordless), sort_keys=True
            ),
            golden,
        )
        # SD-119: the chain-advance path exists but a join with no
        # sub-session chain metadata is a no-op -- this receipt never carries
        # a chain key, byte-identical to pre-SD-119.
        sys.path.insert(0, str(ROOT / "utilities"))
        import dispatch_subsession_advance as subsession_advance
        from types import SimpleNamespace

        no_chain = subsession_advance.coordinate_chain_advance_from_joined_rows(
            self.jobs, PARENT, {"att-child": SimpleNamespace(
                attempt_id="att-child", status="done", metadata={},
            )},
        )
        self.assertIsNone(no_chain)
        self.assertNotIn("chain_id", json.dumps(normalized, sort_keys=True))

    def test_negotiated_advanced_record_attaches_v3_block(self):
        record = {
            "schema_version": 1,
            "stage_advance_id": "sadv-" + "0" * 64,
            "route_id": "rt-0000000000000000",
            "route_hash": "sha256:" + "0" * 64,
            "predecessor_node": "plan",
            "predecessor_terminal_attempt_id": "att-plan",
            "successor_node": "execute",
            "successor_attempt_id": "att-execute",
            "claim_key": ["sha256:" + "0" * 64, "execute", 0],
            "brief_template_digest": "sha256:" + "1" * 64,
            "outcome": "advanced",
            "reason": "",
            "registered": True,
            "started": True,
            "child_spawned": True,
        }
        normalized = self._normalize(
            accept_stage_advance=True, stage_advance_record=record
        )
        self.assertEqual(normalized["schema_version"], 3)
        self.assertEqual(normalized["stage_advance"], record)


class ObserverGenerationEndTest(unittest.TestCase):
    """How one resumed generation ends decides who observes the duty next."""

    ATTEMPT = "att-generation-end"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.jobs = self.base / "jobs.log"
        self.module = load_completion_module()
        import dispatch_batch_obligations as batch
        self.batch = batch
        self.leases = []
        real_acquire = batch.acquire

        def acquire(*args, **kwargs):
            fd = real_acquire(*args, **kwargs)
            if fd is not None:
                self.leases.append(fd)
            return fd

        patcher = mock.patch.object(batch, "acquire", side_effect=acquire)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._release_leases)

    def _release_leases(self):
        # An exiting observer process releases its lease the same way.
        while self.leases:
            try:
                os.close(self.leases.pop())
            except OSError:
                pass

    def _duty(self, outcome):
        created = self.module.parser().parse_args([
            "--queue-socket", str(self.base / "app-server-control" / "app-server-control.sock"),
            "--jobs", str(self.jobs), "--parent-session-id", SESSION, "--thread-id", SESSION,
            "--sealed-batch-id", "batch-generation-end", "--attempt-id", self.ATTEMPT,
            "--timeout", "86400"])
        duty_id, _record = self.batch.create(created)
        self.batch.update(self.jobs, duty_id, state="delivery-pending",
                          reason="result-settled", outcome=outcome)
        return duty_id

    def _resume(self, duty_id):
        args = SimpleNamespace(jobs=self.jobs, resume_obligation=duty_id,
                               obligation_lock_fd=None, service_current=None,
                               ensure_obligations=False)
        return self.module.execute(args)

    def test_resolved_ledger_completes_the_duty_in_one_observation_without_successor(self):
        import dispatch_contract as contract
        import dispatch_completion_join as join
        self.jobs.write_text(
            "t\topen\t/repo\t/wt\tended\t"
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,worker_type=stage,unit=qa/test,"
            "launch_claimed=1,launch_outcome=never-launched,"
            "parent_completion_delivery=codex-native-queue,"
            f"attempt_id={self.ATTEMPT},parent_sid={SESSION},harness=codex\n")
        self.assertTrue(contract.close_attempt_row(self.jobs, self.ATTEMPT, "dead-exact-pid"))
        record_path = join.materialize_after_terminal_close(self.jobs, self.ATTEMPT)
        stored = json.loads(record_path.read_text())
        # The notice carrier already retired this exact delivery.
        record_path.write_text(json.dumps(
            {**stored, "state": "rejected", "expiry_reason": "notice-obligation-resolved"}))
        duty_id = self._duty(stored["receipt"])

        with mock.patch.object(self.batch, "handoff_observer") as handoff, \
             mock.patch.object(self.batch, "request_runner") as runner, \
             mock.patch.object(self.batch.subprocess, "Popen",
                               side_effect=AssertionError("no successor")), \
             mock.patch.object(self.module, "deliver_to_native_queue",
                               side_effect=AssertionError("nothing to send")):
            result, code = self._resume(duty_id)

        self.assertEqual((code, result["status"], result["reason"]),
                         (0, "accepted", "delivery-resolved"))
        duty = self.batch.read(self.jobs, duty_id)
        self.assertEqual((duty["state"], duty["reason"], duty["delivery"]),
                         ("complete", "delivery-resolved", "resolved"))
        handoff.assert_not_called()
        runner.assert_not_called()

    def test_immediate_pending_end_returns_to_the_runner_instead_of_a_successor(self):
        self.jobs.write_text("fixture\n", encoding="utf-8")
        duty_id = self._duty({"schema_version": 2, "state": "ready", "children": []})
        for state, reason in (("partial", "cached-outcome-delivery-partial"),
                              ("changed", "cached-outcome-identity-unavailable")):
            with self.subTest(state=state):
                self._release_leases()
                with mock.patch("dispatch_completion_join.cached_batch_delivery_state",
                                return_value=state), \
                     mock.patch.object(self.module, "deliver_to_native_queue",
                                       side_effect=AssertionError("never resent")), \
                     mock.patch.object(self.batch, "handoff_observer") as handoff, \
                     mock.patch.object(self.batch, "request_runner") as runner:
                    result, code = self._resume(duty_id)
                self.assertEqual((code, result["reason"]), (75, reason))
                self.assertEqual(self.batch.read(self.jobs, duty_id)["state"], "delivery-pending")
                handoff.assert_not_called()
                runner.assert_called_once_with(self.jobs)

        self._release_leases()
        with mock.patch.object(self.module, "_execute_once",
                               side_effect=self.module.CompletionError("join-contract-failed")), \
             mock.patch.object(self.batch, "handoff_observer") as handoff, \
             mock.patch.object(self.batch, "request_runner") as runner:
            with self.assertRaises(self.module.CompletionError):
                self._resume(duty_id)
        handoff.assert_not_called()
        runner.assert_called_once_with(self.jobs)

    def test_only_a_spent_time_budget_hands_the_lease_to_a_successor(self):
        self.jobs.write_text("fixture\n", encoding="utf-8")
        duty_id = self._duty({"schema_version": 2, "state": "ready", "children": []})

        def watch_deadline(args):
            args._time_budget_spent = True
            return {"schema_version": 1, "status": "retryable", "reason": "watch-deadline"}, 75

        with mock.patch.object(self.module, "_execute_once", side_effect=watch_deadline), \
             mock.patch.object(self.batch, "handoff_observer", return_value=True) as handoff, \
             mock.patch.object(self.batch, "request_runner") as runner:
            self._resume(duty_id)
        handoff.assert_called_once()
        runner.assert_not_called()

    # --- U3: an observer on an older release hands its duty to the installed release ---------

    def _observing_duty(self, batch="batch-release-moved"):
        self.jobs.write_text("fixture\n", encoding="utf-8")
        created = self.module.parser().parse_args([
            "--queue-socket", str(self.base / "app-server-control" / "app-server-control.sock"),
            "--jobs", str(self.jobs), "--parent-session-id", SESSION, "--thread-id", SESSION,
            "--sealed-batch-id", batch, "--attempt-id", self.ATTEMPT,
            "--timeout", "86400"])
        duty_id, _record = self.batch.create(created)
        return duty_id

    def _run_observer(self, binding_values, *, joins):
        """Run a resumed observer whose join never finishes; `joins` caps the fixture's loop."""
        import peer_obligations
        import dispatch_supervision
        duty_id = self._observing_duty()
        join_calls = []

        def join(_args, _attempts):
            join_calls.append(1)
            if len(join_calls) > joins:
                raise self.module.ObserverOwnershipLost("fixture-stop")
            return {"schema_version": 2, "state": "timeout"}

        with mock.patch.object(peer_obligations, "release_successor_binding",
                               side_effect=binding_values) as binding, \
             mock.patch.object(self.module, "run_join", side_effect=join), \
             mock.patch.object(self.module, "wait_for_session_launch_claims"), \
             mock.patch.object(self.module, "parent_session_stop_reason", return_value=""), \
             mock.patch.object(dispatch_supervision, "materialize", return_value=[]) as materialize, \
             mock.patch.object(self.batch, "handoff_observer", return_value=True) as handoff, \
             mock.patch.object(self.batch, "request_runner") as runner:
            result, code = self._resume(duty_id)
        return duty_id, result, code, join_calls, binding, materialize, handoff, runner

    def test_an_observer_of_an_older_release_passes_its_lease_on_before_the_next_join(self):
        # T7: the install moved while this observer waited; its next join must not run old code.
        duty_id, result, code, joins, _binding, materialize, handoff, runner = self._run_observer(
            ["/data/current"], joins=1)
        self.assertEqual((code, result["reason"]), (75, "observer-release-moved"))
        self.assertEqual(joins, [])  # the older release's settle is never called again
        duty = self.batch.read(self.jobs, duty_id)
        self.assertEqual((duty["state"], duty["reason"], duty["delivery"]),
                         ("unknown", "observer-release-moved", "pending"))
        handoff.assert_called_once()
        self.assertEqual(handoff.call_args.kwargs["service_current"], "/data/current")
        runner.assert_not_called()
        # No parent notice: the wait was left through the same path as a lost lease.
        materialize.assert_not_called()

    def test_the_move_happens_at_the_next_checkpoint_after_the_install_not_before(self):
        _duty, result, _code, joins, binding, _materialize, handoff, _runner = self._run_observer(
            [None, None, "/data/current"], joins=5)
        self.assertEqual(result["reason"], "observer-release-moved")
        self.assertEqual(len(joins), 2)  # joins ran while nothing was installed; none after
        self.assertEqual(binding.call_count, 3)
        handoff.assert_called_once()

    # --- an observer past retention with no Codex execution left ends itself ----------------

    def _age(self, duty_id, days):
        self.batch.update(self.jobs, duty_id, accepted_at=time.time() - days * 86400)

    def _expiry_patches(self, *, absent):
        import peer_obligations
        import dispatch_supervision
        self.batch._EXPIRY_PROBE.clear()
        self.addCleanup(self.batch._EXPIRY_PROBE.clear)
        return (
            mock.patch.object(self.batch, "_codex_execution_absent", return_value=absent),
            mock.patch.object(peer_obligations, "ensure_normal_runner", return_value=False),
            mock.patch.object(peer_obligations, "request_dispatch_reconciliation",
                              return_value=False),
            mock.patch.object(peer_obligations, "release_successor_binding", return_value=None),
            mock.patch.object(self.module, "wait_for_session_launch_claims"),
            mock.patch.object(self.module, "parent_session_stop_reason", return_value=""),
            mock.patch.object(self.batch.subprocess, "Popen",
                              side_effect=AssertionError("no successor")),
            mock.patch.object(self.batch, "handoff_observer",
                              side_effect=AssertionError("no handoff")),
            mock.patch.object(self.batch, "request_runner",
                              side_effect=AssertionError("no runner request")),
        )

    def _run_with(self, patches, duty_id, extra=()):
        with contextlib.ExitStack() as stack:
            for patch in (*patches, *extra):
                stack.enter_context(patch)
            return self._resume(duty_id)

    def _timeout_then_ownership_lost(self, joins):
        def join(_args, _attempts):
            joins.append(1)
            if len(joins) > 1:
                raise self.module.ObserverOwnershipLost("fixture-stop")
            return {"schema_version": 2, "state": "timeout"}
        return mock.patch.object(self.module, "run_join", side_effect=join)

    def test_long_lived_observer_ends_itself_on_the_same_judgment_while_waiting(self):
        duty_id = self._observing_duty()
        self._age(duty_id, 15)
        joins = []
        result, code = self._run_with(
            self._expiry_patches(absent=True), duty_id,
            extra=(self._timeout_then_ownership_lost(joins),))
        self.assertEqual((code, result["status"], result["reason"]),
                         (0, "expired", "expired-no-codex-execution"))
        record = self.batch.read(self.jobs, duty_id)
        self.assertEqual((record["state"], record["reason"]),
                         ("expired", "expired-no-codex-execution"))
        self.assertEqual(len(joins), 1)  # stopped at the first checkpoint, no second join

    def test_the_duty_says_it_waits_for_the_network(self):
        import dispatch_replacement
        import dispatch_supervision
        duty_id = self._observing_duty()
        aid, = self.batch.read(self.jobs, duty_id)["effective_attempts"]
        look = {"source_attempt_id": aid, "state": "needs-attention", "node": "__owner__"}
        for reason, recorded in ((dispatch_replacement.NETWORK_WAIT, dispatch_replacement.NETWORK_WAIT),
                                 ("replacement-launch-pending", "replacement-checkpoint")):
            with self.subTest(reason=reason):
                self._release_leases()
                self._run_with(self._expiry_patches(absent=False)[:-1], duty_id, extra=(
                    self._timeout_then_ownership_lost([]),
                    mock.patch.object(self.batch, "request_runner"),
                    mock.patch.object(dispatch_supervision.time, "sleep"),
                    mock.patch.object(dispatch_replacement, "advance_batch",
                                      return_value=({aid}, [], [{**look, "reason": reason}]))))
                self.assertEqual(self.batch.read(self.jobs, duty_id)["reason"], recorded)
                self.assertEqual(dispatch_replacement.network_wait_recorded(self.jobs, aid),
                                 reason == dispatch_replacement.NETWORK_WAIT)
        # The record outlives its observer; what it waits for is only said while that one is seen alive.
        gone = subprocess.Popen(["true"])
        gone.wait()
        mine = self.batch.read(self.jobs, duty_id)["observer"]
        for observer, seen in ((mine, True), ({**mine, "pid": gone.pid}, False),
                               ({**mine, "pid_start": "1"}, False), ({"pid": mine["pid"]}, False), (None, False)):
            with self.subTest(observer=observer):
                self.batch.update(self.jobs, duty_id, reason=dispatch_replacement.NETWORK_WAIT, observer=observer)
                self.assertEqual(dispatch_replacement.network_wait_recorded(self.jobs, aid), seen)

    def test_long_lived_observer_ends_itself_at_the_projection_wait(self):
        import dispatch_supervision
        duty_id = self._observing_duty()
        self._age(duty_id, 15)
        calls = []

        def wait(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {"schema_version": 2, "state": "ready", "children": [],
                        "replacement_lineage": []}
            kwargs["stop_check"]()
            raise AssertionError("the stop check must end the wait")

        result, code = self._run_with(
            self._expiry_patches(absent=True), duty_id,
            extra=(mock.patch.object(dispatch_supervision, "wait_for_batch", side_effect=wait),))
        self.assertEqual(len(calls), 2)
        self.assertEqual((code, result["status"]), (0, "expired"))
        self.assertEqual(self.batch.read(self.jobs, duty_id)["state"], "expired")

    def test_long_lived_observer_ends_itself_while_delivering(self):
        self.jobs.write_text("fixture\n", encoding="utf-8")
        duty_id = self._duty({"schema_version": 2, "state": "ready", "children": []})
        self._age(duty_id, 15)
        result, code = self._run_with(
            self._expiry_patches(absent=True), duty_id,
            extra=(mock.patch("dispatch_completion_join.cached_batch_delivery_state",
                              return_value="current"),
                   mock.patch.object(self.module, "deliver_to_native_queue",
                                     side_effect=AssertionError("expired, never sent"))))
        self.assertEqual((code, result["status"]), (0, "expired"))
        record = self.batch.read(self.jobs, duty_id)
        self.assertEqual(record["state"], "expired")
        self.assertEqual(record["expired_from"]["state"], "delivery-pending")
        self.assertIsNotNone(record["outcome"])

    def test_observer_keeps_waiting_when_the_duty_is_not_expirable(self):
        for name, days, absent in (("inside retention", 13, True),
                                   ("absence not confirmed", 15, False)):
            with self.subTest(name):
                self._release_leases()
                duty_id = self._observing_duty("batch-keep-" + name.replace(" ", "-"))
                self._age(duty_id, days)
                joins = []
                patches = self._expiry_patches(absent=absent)
                # a pending end keeps its normal route to the runner, as before
                with contextlib.ExitStack() as stack:
                    for patch in patches[:-1]:
                        stack.enter_context(patch)
                    runner = stack.enter_context(
                        mock.patch.object(self.batch, "request_runner"))
                    stack.enter_context(self._timeout_then_ownership_lost(joins))
                    result, code = self._resume(duty_id)
                self.assertEqual((code, result["reason"]),
                                 (75, "completion-observer-ownership-lost"))
                self.assertEqual(len(joins), 2)  # kept waiting past the first checkpoint
                self.assertEqual(self.batch.read(self.jobs, duty_id)["state"], "observing")
                self._release_leases()
                # control: the same duty, expirable, does end
                self._age(duty_id, 15)
                self.batch._EXPIRY_PROBE.clear()
                result, code = self._run_with(
                    self._expiry_patches(absent=True), duty_id,
                    extra=(self._timeout_then_ownership_lost([]),))
                self.assertEqual(result["status"], "expired")

    # --- a join that fails every round still reaches the expiry judgment ----------------------

    def _join_fails_then_ownership_lost(self, joins, failures=3):
        def join(_args, _attempts):
            joins.append(1)
            if len(joins) > failures:
                raise self.module.ObserverOwnershipLost("fixture-stop")
            raise RuntimeError("fixture join failure")
        return mock.patch.object(self.module, "run_join", side_effect=join)

    def _no_pause(self):
        import dispatch_supervision
        return mock.patch.object(dispatch_supervision.time, "sleep")

    def test_observer_whose_join_fails_every_round_ends_on_the_expiry_judgment(self):
        duty_id = self._observing_duty("batch-join-fails")
        self._age(duty_id, 15)
        joins = []
        result, code = self._run_with(
            self._expiry_patches(absent=True), duty_id,
            extra=(self._join_fails_then_ownership_lost(joins), self._no_pause()))
        self.assertEqual((code, result["status"], result["reason"]),
                         (0, "expired", "expired-no-codex-execution"))
        self.assertEqual(len(joins), 1)  # ended on the first error round
        record = self.batch.read(self.jobs, duty_id)
        self.assertEqual((record["state"], record["reason"]),
                         ("expired", "expired-no-codex-execution"))
        self.assertEqual({key: record["observer_error"][key] for key in ("type", "text")},
                         {"type": "RuntimeError", "text": "fixture join failure"})

    def test_observer_whose_join_fails_every_round_keeps_waiting_when_not_expirable(self):
        for name, days, absent in (("inside retention", 13, True),
                                   ("execution left", 15, False)):
            with self.subTest(name):
                self._release_leases()
                duty_id = self._observing_duty("batch-join-fails-" + name.replace(" ", "-"))
                self._age(duty_id, days)
                joins = []
                patches = self._expiry_patches(absent=absent)
                with contextlib.ExitStack() as stack:
                    judged = stack.enter_context(patches[0])
                    for patch in patches[1:-1]:
                        stack.enter_context(patch)
                    stack.enter_context(mock.patch.object(self.batch, "request_runner"))
                    writes = stack.enter_context(mock.patch.object(
                        self.module, "_update_duty", wraps=self.module._update_duty))
                    stack.enter_context(self._join_fails_then_ownership_lost(joins))
                    stack.enter_context(self._no_pause())
                    result, code = self._resume(duty_id)
                self.assertEqual((code, result["reason"]),
                                 (75, "completion-observer-ownership-lost"))
                self.assertEqual(len(joins), 4)  # three error rounds, then the fixture stop
                record = self.batch.read(self.jobs, duty_id)
                self.assertEqual(record["state"], "observing")
                self.assertEqual(record["observer_error"]["type"], "RuntimeError")
                causes = [call for call in writes.call_args_list
                          if "observer_error" in call.kwargs]
                self.assertEqual(len(causes), 1)  # the same cause is written once
                # inside retention costs no judgment; past it, one judgment per probe window
                self.assertEqual(judged.call_count, 0 if days < 14 else 1)

    def test_inside_retention_costs_no_judgment(self):
        duty_id = self._observing_duty()
        self._age(duty_id, 13)
        joins = []
        patches = self._expiry_patches(absent=True)
        with contextlib.ExitStack() as stack:
            spy = stack.enter_context(patches[0])
            for patch in patches[1:-1]:
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(self.batch, "request_runner"))
            stack.enter_context(self._timeout_then_ownership_lost(joins))
            self._resume(duty_id)
        spy.assert_not_called()

    def test_a_failed_handoff_returns_the_duty_to_the_runner(self):
        import peer_obligations
        duty_id = self._observing_duty()
        with mock.patch.object(peer_obligations, "release_successor_binding",
                               return_value="/data/current"), \
             mock.patch.object(self.module, "wait_for_session_launch_claims"), \
             mock.patch.object(self.batch, "handoff_observer", return_value=False) as handoff, \
             mock.patch.object(self.batch, "request_runner") as runner:
            result, code = self._resume(duty_id)
        self.assertEqual((code, result["reason"]), (75, "observer-release-moved"))
        handoff.assert_called_once()
        runner.assert_called_once_with(self.jobs)

    def test_a_first_generation_observer_without_a_parent_lifetime_checks_before_its_long_join(self):
        # Real delay bound for this shape (no parent lifetime, not resumed): the check runs each
        # time a join is entered; one in-flight join is not interrupted (<= its --timeout).
        import peer_obligations
        args = SimpleNamespace(parent_lifetime=None, _resume_execution=False, timeout=3600.0,
                               interval=2.0)
        with mock.patch.object(peer_obligations, "release_successor_binding", return_value=None), \
             mock.patch.object(self.module, "run_join", return_value={"state": "ready"}) as join:
            self.module._join_checkpoint(args, {"att-child"})
        self.assertIs(join.call_args.args[0], args)  # one unbounded join, as before
        with mock.patch.object(peer_obligations, "release_successor_binding",
                               return_value="/data/current"), \
             mock.patch.object(self.module, "run_join") as join:
            with self.assertRaises(self.module.ObserverReleaseMoved):
                self.module._join_checkpoint(args, {"att-child"})
        join.assert_not_called()

    def test_a_lease_this_observer_lost_is_never_moved(self):
        import peer_obligations
        args = SimpleNamespace(parent_lifetime=None, _resume_execution=True, timeout=600.0,
                               interval=1.0)
        with mock.patch.object(self.module, "_observer_ownership_lost", return_value=True), \
             mock.patch.object(peer_obligations, "release_successor_binding",
                               return_value="/data/current") as binding, \
             mock.patch.object(self.module, "run_join", return_value={"state": "timeout"}) as join:
            self.module._join_checkpoint(args, {"att-child"})
        binding.assert_not_called()
        join.assert_called_once()

    def test_delivery_never_consults_the_installed_release(self):
        # T7c: once an outcome is stored the observer is delivering; that is not a safe point.
        import peer_obligations
        self.jobs.write_text("fixture\n", encoding="utf-8")
        duty_id = self._duty({"schema_version": 2, "state": "ready", "children": []})
        with mock.patch.object(peer_obligations, "release_successor_binding",
                               return_value="/data/current") as binding, \
             mock.patch("dispatch_completion_join.cached_batch_delivery_state",
                        return_value="partial"), \
             mock.patch.object(self.module, "deliver_to_native_queue",
                               side_effect=AssertionError("never resent")), \
             mock.patch.object(self.batch, "handoff_observer") as handoff, \
             mock.patch.object(self.batch, "request_runner") as runner:
            result, code = self._resume(duty_id)
        self.assertEqual((code, result["reason"]), (75, "cached-outcome-delivery-partial"))
        binding.assert_not_called()
        handoff.assert_not_called()
        runner.assert_called_once_with(self.jobs)

    def test_native_queue_deadline_marks_the_budget_spent(self):
        args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                               jobs=self.base / "jobs.log", timeout=0.0,
                               delivery_retry_interval=0.05)
        result = self.module.deliver_to_native_queue(args, {}, {self.ATTEMPT})
        self.assertEqual(result["reason"], "native-queue-timeout")
        self.assertTrue(args._time_budget_spent)

        stopped = SimpleNamespace(**{**vars(args), "timeout": 30.0})
        del stopped._time_budget_spent
        result = self.module.deliver_to_native_queue(
            stopped, {}, {self.ATTEMPT}, stop_check=lambda: "parent-session-ended")
        self.assertEqual(result["reason"], "parent-session-ended")
        self.assertFalse(getattr(stopped, "_time_budget_spent", False))


class NativeQueueDeliveryTest(unittest.TestCase):
    @staticmethod
    def _ledger_record(module, delivery_id, receipt, attempt_ids, *, revision="revision",
                       state="pending", attempts=0, acked_by=None):
        digest = module.pending_delivery._canonical_receipt_digest(receipt)
        return {
            "schema_version": 1, "delivery_id": delivery_id,
            "recipient_kind": "codex-native-queue",
            "recipient_digest": module.pending_delivery.recipient_digest(SESSION),
            "session_generation": "", "session_generation_supported": "0",
            "attempt_ids": list(attempt_ids), "parent_attempt_id": "att-parent",
            "route_id": "route-fixture", "route_node": "execute",
            "receipt_digest": digest, "receipt": receipt,
            "row_revisions": {attempt: revision for attempt in attempt_ids},
            "lineage": [], "state": state, "attempts": attempts,
            "claim_authority": "deliverer-unproven", "acked_by": acked_by,
        }

    def test_each_exact_observation_pass_owns_and_closes_one_queue_session(self):
        module = load_completion_module()

        class Session:
            def __init__(self, path, *, timeout):
                self.path = path
                self.timeout = timeout
                self.close_count = 0

            def close(self):
                self.close_count += 1

        sessions = []

        def new_session(path, *, timeout):
            value = Session(path, timeout=timeout)
            sessions.append(value)
            return value

        args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                               jobs=Path("/tmp/jobs.log"), timeout=2.0,
                               delivery_retry_interval=0.01)
        row = SimpleNamespace(attempt_id="att-one", metadata={})
        with mock.patch.object(module, "_queue_target_from_rows",
                               side_effect=[SESSION, "successor-thread"]), \
             mock.patch.object(module, "current_session_children", return_value=[row]), \
             mock.patch.object(module.codex_queue_delivery, "DeliverySession", side_effect=new_session), \
             mock.patch.object(module, "_native_queue_delivery_once", side_effect=[
                 {"status": "sent-ambiguous", "submitted": True},
                 {"status": "accepted"},
             ]) as deliver, \
             mock.patch.object(module.time, "sleep"):
            result = module.deliver_to_native_queue(args, {"receipt": True}, {"att-one"})

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(len(sessions), 2)
        self.assertIsNot(sessions[0], sessions[1])
        self.assertEqual([session.close_count for session in sessions], [1, 1])
        self.assertEqual([call.kwargs["delivery_target"] for call in deliver.call_args_list],
                         [SESSION, "successor-thread"])
        self.assertEqual([call.kwargs["allow_enqueue"] for call in deliver.call_args_list],
                         [True, True], "accepted by the old thread's queue only: the new one is given it once")

    def test_unchanged_delivery_uses_bounded_exponential_idle_observations(self):
        module = load_completion_module()
        args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                               jobs=Path("/tmp/jobs.log"), timeout=60.0,
                               delivery_retry_interval=0.01)
        row = SimpleNamespace(attempt_id="att-one", metadata={})
        checks = {"count": 0}

        def stop():
            checks["count"] += 1
            return "fixture-stop" if checks["count"] >= 8 else ""

        class Session:
            def __init__(self, path, *, timeout):
                self.path = path

            def close(self):
                pass

        with mock.patch.object(module, "current_session_children", return_value=[row]), \
             mock.patch.object(module, "_queue_target_from_rows", return_value=SESSION), \
             mock.patch.object(module.codex_queue_delivery, "DeliverySession", side_effect=Session), \
             mock.patch.object(module, "_native_queue_delivery_once", return_value={
                 "status": "sent-ambiguous", "reason": "native-queue-consumption-pending",
                 "submitted": True, "client_user_message_id": "delivery-stable"}) as observe, \
             mock.patch.object(module.time, "sleep") as sleep:
            result = module.deliver_to_native_queue(args, {"receipt": True}, {"att-one"},
                                                    stop_check=stop)

        self.assertEqual(result["reason"], "fixture-stop")
        self.assertEqual(observe.call_count, 4)
        waits = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(len(waits), 3)
        for actual, expected in zip(waits, [0.05, 0.085, 0.1445]):
            self.assertAlmostEqual(actual, expected)

    def test_only_an_item_the_thread_already_holds_is_looked_at_less_often(self):
        module = load_completion_module()
        refused = module.codex_queue_delivery.QueueDeliveryError
        for name, answer, longest in (
                ("accepted", {"status": "sent-ambiguous", "submitted": True,
                              "reason": "native-queue-consumption-pending"}, 60.0),
                ("in history twice", refused("queue-peer-history-conflict"), 60.0),
                ("not sent", refused("queue-thread-unavailable"), 15.0)):
            args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                                   jobs=Path("/tmp/jobs.log"), timeout=3600.0,
                                   delivery_retry_interval=2.0)
            row = SimpleNamespace(attempt_id="att-one", metadata={})
            stops = iter([""] * 24 + ["fixture-stop"])
            with self.subTest(name), \
                 mock.patch.object(module, "current_session_children", return_value=[row]), \
                 mock.patch.object(module, "_queue_target_from_rows", return_value=SESSION), \
                 mock.patch.object(module.codex_queue_delivery, "DeliverySession"), \
                 mock.patch.object(module, "_native_queue_delivery_once",
                                   side_effect=itertools.repeat(answer) if isinstance(answer, dict)
                                   else answer), \
                 mock.patch.object(module.time, "sleep") as sleep:
                module.deliver_to_native_queue(args, {"receipt": True}, {"att-one"},
                                               stop_check=lambda: next(stops))
                waits = [call.args[0] for call in sleep.call_args_list]
                self.assertEqual(waits[0], 2.0)
                self.assertEqual(max(waits), longest)
                self.assertEqual(waits, sorted(waits))

    def test_courier_retry_deferral_is_waited_out_not_a_new_observation(self):
        # The ledger's deferral names a different remaining time on every
        # pass. Read as a new observation, it reset this wait to 2 s forever
        # while the courier admitted a claim only every 15 s.
        module = load_completion_module()
        args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                               jobs=Path("/tmp/jobs.log"), timeout=600.0,
                               delivery_retry_interval=2.0)
        row = SimpleNamespace(attempt_id="att-one", metadata={})
        checks = {"count": 0}

        def stop():
            checks["count"] += 1
            return "fixture-stop" if checks["count"] >= 10 else ""

        class Session:
            def __init__(self, path, *, timeout):
                self.path = path

            def close(self):
                pass

        failed = module.codex_queue_delivery.QueueDeliveryError("queue-thread-unavailable")
        deferred = [module.pending_delivery.PendingDeliveryError(
            "pending-delivery-retry-deferred", f"remaining_ns={seconds * 1_000_000_000}")
            for seconds in (14, 13)]
        with mock.patch.object(module, "current_session_children", return_value=[row]), \
             mock.patch.object(module, "_queue_target_from_rows", return_value=SESSION), \
             mock.patch.object(module.codex_queue_delivery, "DeliverySession", side_effect=Session), \
             mock.patch.object(module, "_native_queue_delivery_once",
                               side_effect=[failed, deferred[0], failed, deferred[1], failed]), \
             mock.patch.object(module.time, "sleep") as sleep:
            result = module.deliver_to_native_queue(args, {"receipt": True}, {"att-one"},
                                                    stop_check=stop)

        self.assertEqual(result["reason"], "fixture-stop")
        waits = [call.args[0] for call in sleep.call_args_list]
        # failure, deferral (waited out), the same failure again backs off.
        self.assertEqual(len(waits), 4)
        for actual, expected in zip(waits, [2.0, 14.0, 3.4, 13.0]):
            self.assertAlmostEqual(actual, expected)

    def test_standalone_stage_close_creates_the_real_ledger_then_queue_delivery_acks_it(self):
        # Exercise the real close, materializer, session-row lookup and ledger;
        # stub only the native queue transport, never the delivery record.
        module = load_completion_module()
        import dispatch_contract as contract
        import dispatch_completion_join as join

        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            attempt = "att-standalone-first-now"
            jobs.write_text(
                "t\topen\t/repo\t/wt\tfirst-now\t"
                "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                "execution_surface=registered-headless,registered_worker=1,"
                "fallback_hop=same-harness-headless,worker_type=stage,unit=qa/test,"
                "launch_claimed=1,launch_outcome=never-launched,"
                "parent_completion_delivery=codex-native-queue,"
                f"attempt_id={attempt},parent_sid={SESSION},harness=codex\n")
            self.assertTrue(contract.close_attempt_row(jobs, attempt, "dead-exact-pid"))
            record_path = join.materialize_after_terminal_close(jobs, attempt)
            self.assertIsNotNone(record_path)
            args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"),
                                   thread_id=SESSION, jobs=jobs, timeout=1.0,
                                   delivery_retry_interval=0.01)
            receipt = json.loads(record_path.read_text())["receipt"]
            with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                    "thread": {"id": SESSION, "cwd": "/repo"}}), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                   return_value={"status": "consumed", "turn_id": "turn-standalone",
                                                 "turn_status": "completed"}) as send, \
                 mock.patch("peer_obligations.retain_registered_completion", return_value=True):
                result = module.deliver_to_native_queue(args, receipt, {attempt})
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(json.loads(record_path.read_text())["state"], "acked")
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["thread_id"], SESSION)
            self.assertIn(attempt, send.call_args.kwargs["message"])

    def _closed_without_record(self, tmp, attempt="att-observer-makes-record"):
        import dispatch_contract as contract
        jobs = Path(tmp) / "jobs.log"
        jobs.write_text(
            "t\topen\t/repo\t/wt\tobserver\t"
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,worker_type=stage,unit=qa/test,"
            "launch_claimed=1,launch_outcome=never-launched,"
            "parent_completion_delivery=codex-native-queue,"
            f"attempt_id={attempt},parent_sid={SESSION},harness=codex\n")
        self.assertTrue(contract.close_attempt_row(jobs, attempt, "dead-exact-pid"))
        # The close's first call made nothing: take the receipt it would have made, then drop the file.
        import dispatch_completion_join as join
        made = join.materialize_after_terminal_close(jobs, attempt)
        self.receipt = json.loads(made.read_text())["receipt"]
        made.unlink()
        args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                               jobs=jobs, timeout=5.0, delivery_retry_interval=0.01)
        return jobs, attempt, args

    def test_the_observer_makes_the_record_the_close_did_not_make_and_delivers_once(self):
        module = load_completion_module()
        import dispatch_pending_delivery as pending
        with tempfile.TemporaryDirectory() as tmp:
            jobs, attempt, args = self._closed_without_record(tmp)
            root = jobs.resolve().parent
            row = module.current_session_children(jobs, SESSION, {attempt}, "codex-native-queue")[0]
            delivery_id = row.metadata["delivery_id"]
            self.assertIsNone(pending.read(root, SESSION, delivery_id))
            with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                    "thread": {"id": SESSION, "cwd": "/repo"}}), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                   return_value={"status": "consumed", "turn_id": "turn-made",
                                                 "turn_status": "completed"}) as send, \
                 mock.patch("peer_obligations.retain_registered_completion", return_value=True):
                result = module.deliver_to_native_queue(args, self.receipt, {attempt})
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(pending.read(root, SESSION, delivery_id)["state"], "acked")
            self.assertEqual(len(list((root / "pending-delivery").glob("*/*.json"))), 1)
            send.assert_called_once()

    def test_an_unapproved_result_waits_with_its_reason_and_is_delivered_once_after_approval(self):
        module = load_completion_module()
        import dispatch_completion_join as join
        import dispatch_pending_delivery as pending
        with tempfile.TemporaryDirectory() as tmp:
            jobs, attempt, args = self._closed_without_record(tmp)
            root = jobs.resolve().parent
            asked = []
            real = join.materialize_after_terminal_close

            def approved_on_third_ask(jobs_path, attempt_id, **kwargs):
                asked.append(attempt_id)
                if len(asked) < 3:
                    kwargs["on_reason"]("admission-pending")
                    return None
                return real(jobs_path, attempt_id, **kwargs)

            args._obligation_id = "duty-fixture"
            with mock.patch.object(join, "materialize_after_terminal_close",
                                   side_effect=approved_on_third_ask), \
                 mock.patch.object(module, "_update_duty") as update, \
                 mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                     "thread": {"id": SESSION, "cwd": "/repo"}}) as rpc, \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                   return_value={"status": "consumed", "turn_id": "turn-late",
                                                 "turn_status": "completed"}) as send, \
                 mock.patch("peer_obligations.retain_registered_completion", return_value=True):
                result = module.deliver_to_native_queue(args, self.receipt, {attempt})
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(len(asked), 3)
            send.assert_called_once()
            # The waiting reason is kept on the duty once, not once per retry.
            reasons = [call.kwargs.get("reason") for call in update.call_args_list]
            self.assertEqual(reasons, ["native-queue-record-waiting:admission-pending"])
            self.assertEqual(len(list((root / "pending-delivery").glob("*/*.json"))), 1)

    def test_the_record_is_made_before_the_socket_so_a_dead_socket_loses_nothing(self):
        module = load_completion_module()
        import dispatch_pending_delivery as pending
        with tempfile.TemporaryDirectory() as tmp:
            jobs, attempt, args = self._closed_without_record(tmp)
            root = jobs.resolve().parent
            row = module.current_session_children(jobs, SESSION, {attempt}, "codex-native-queue")[0]
            delivery_id = row.metadata["delivery_id"]
            seen = []

            def rpc(*_args, **_kwargs):
                seen.append(pending.read(root, SESSION, delivery_id) is not None)
                if len(seen) == 1:
                    raise module.codex_queue_delivery.QueueDeliveryError("socket-closed")
                return {"thread": {"id": SESSION, "cwd": "/repo"}}

            with mock.patch.object(module.codex_queue_delivery, "_rpc", side_effect=rpc), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                   return_value={"status": "consumed", "turn_id": "turn-back",
                                                 "turn_status": "completed"}) as send, \
                 mock.patch("peer_obligations.retain_registered_completion", return_value=True):
                result = module.deliver_to_native_queue(args, self.receipt, {attempt})
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(seen[0], True, "the record exists when the socket first fails")
            send.assert_called_once()
            self.assertEqual(len(list((root / "pending-delivery").glob("*/*.json"))), 1)

    def test_a_successor_observer_continues_the_same_record_and_sends_once(self):
        # The first observer made the record and died before any send (its memo is gone);
        # the successor the runner starts finds that record and delivers it once.
        module = load_completion_module()
        import dispatch_pending_delivery as pending
        with tempfile.TemporaryDirectory() as tmp:
            jobs, attempt, args = self._closed_without_record(tmp)
            root = jobs.resolve().parent
            rows = module.current_session_children(jobs, SESSION, {attempt}, "codex-native-queue")
            module._ensure_native_records(args, rows, {}, 0.01)
            first = list((root / "pending-delivery").glob("*/*.json"))
            self.assertEqual(len(first), 1)
            with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                    "thread": {"id": SESSION, "cwd": "/repo"}}), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                   return_value={"status": "consumed", "turn_id": "turn-successor",
                                                 "turn_status": "completed"}) as send, \
                 mock.patch("peer_obligations.retain_registered_completion", return_value=True):
                result = module.deliver_to_native_queue(args, self.receipt, {attempt})
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(list((root / "pending-delivery").glob("*/*.json")), first)
            send.assert_called_once()

    def test_strict_history_receipt_retries_ack_without_resending(self):
        # Real close, ledger and native history projection; only the thread
        # read RPC and the receiver duty store are stubbed. Strict history used
        # to return a turn without status, so a proven consumption was demoted
        # to sent-ambiguous on every pass until the 24 h observer expiry.
        module = load_completion_module()
        import dispatch_contract as contract
        import dispatch_completion_join as join
        spec = importlib.util.spec_from_file_location(
            "codex_queue_delivery_fixture", ROOT / "utilities" / "codex_queue_delivery.test.py")
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)

        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            attempt = "att-strict-history-consumed"
            jobs.write_text(
                "t\topen\t/repo\t/wt\tconsumed\t"
                "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                "execution_surface=registered-headless,registered_worker=1,"
                "fallback_hop=same-harness-headless,worker_type=stage,unit=qa/test,"
                "launch_claimed=1,launch_outcome=never-launched,"
                "parent_completion_delivery=codex-native-queue,"
                f"attempt_id={attempt},parent_sid={SESSION},harness=codex\n")
            self.assertTrue(contract.close_attempt_row(jobs, attempt, "dead-exact-pid"))
            record_path = join.materialize_after_terminal_close(jobs, attempt)
            receipt = json.loads(record_path.read_text())["receipt"]
            args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                                   jobs=jobs, timeout=1.0, delivery_retry_interval=0.01)
            thread = {"thread": {"id": SESSION, "cwd": "/repo"}}
            with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value=thread), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                   side_effect=native_add_result({"status": "queued", "queued_submission_id": "q-1",
                                                 "already_pending": False,
                                                 "started_after_interrupt": False})) as send:
                first = module._native_queue_delivery_once(args, receipt, {attempt})
            self.assertEqual(first["status"], "sent-ambiguous")
            message = send.call_args.kwargs["message"]
            client_id = send.call_args.kwargs["client_message_id"]

            # The parent consumed that exact item in a completed native turn.
            item = {"type": "userMessage", "clientId": client_id,
                    "content": [{"type": "text", "text": message, "text_elements": []}]}
            _home, endpoint, *_rest = fixture.native_fixture(
                Path(tmp) / "native", thread_id=SESSION, projected_ordinal=10,
                entries=[{"turn_id": "turn-consumed", "item_id": "item-1", "ordinal": 1,
                          "item_type": "userMessage", "item": item}])
            args.queue_socket = endpoint
            later = time.time_ns() + 3600 * 1_000_000_000
            with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value=thread), \
                 mock.patch.object(module.pending_delivery.time, "time_ns", return_value=later), \
                 mock.patch("peer_obligations.retain_registered_completion",
                            return_value=True) as retain, \
                 mock.patch.object(module.pending_delivery, "ack_received",
                                   side_effect=OSError("simulated ACK write failure")), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once") as resend:
                first_receipt = module._native_queue_delivery_once(args, receipt, {attempt})
            self.assertEqual(first_receipt["status"], "accepted")
            self.assertEqual(first_receipt["reason"], "native-receipt-ack-pending")
            self.assertEqual(json.loads(record_path.read_text())["state"], "pending")
            resend.assert_not_called()
            with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value=thread), \
                 mock.patch.object(module.pending_delivery.time, "time_ns", return_value=later), \
                 mock.patch("peer_obligations.retain_registered_completion", return_value=True), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once") as retry_send:
                result = module._native_queue_delivery_once(args, receipt, {attempt})
                self.assertEqual(json.loads(record_path.read_text())["state"], "acked")

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["reason"], "native-receipt-settled")
        retry_send.assert_not_called()
        self.assertEqual(retain.call_args.kwargs["receiving_turn"],
                         {"thread_id": SESSION, "turn_id": "turn-consumed", "status": "completed"})

    def test_native_queue_same_transport_failure_survives_observer_recall(self):
        module = load_completion_module()
        from dispatch_pending_delivery import create, read

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            attempt = "att-native-retry"
            delivery_id = "delivery-" + "a" * 32
            receipt = {"schema_version": 2, "state": "ready", "job_registry": str(jobs),
                       "parent_attempt_id": "att-parent", "children": []}
            record = create(
                root=root, recipient_kind="codex-native-queue", recipient_key=SESSION,
                delivery_id=delivery_id, session_generation="",
                session_generation_supported="0", attempt_ids=[attempt],
                parent_attempt_id="att-parent", route_id="rt-native-retry",
                route_node="execute", receipt=receipt,
                receipt_digest=module.pending_delivery._canonical_receipt_digest(receipt),
                row_revisions={attempt: "revision-one"},
            )
            row = SimpleNamespace(
                attempt_id=attempt, raw="terminal-row",
                metadata={"delivery_id": delivery_id,
                          "delivery_recipient_kind": "codex-native-queue",
                          "delivery_row_revision": "revision-one",
                          "delivery_receipt_digest": record["receipt_digest"]},
            )
            args = SimpleNamespace(
                queue_socket=root / "app-server.sock", thread_id=SESSION,
                sealed_batch_id="batch-native-retry", jobs=jobs,
                delivery_retry_interval=0.05,
            )

            class Session:
                def __init__(self, path, *, timeout):
                    self.path = path

                def close(self):
                    pass

            fixed_now = time.time_ns()
            with mock.patch.object(module.codex_queue_delivery, "_rpc", side_effect=lambda _path, method, *_a, **_k: (
                     {"data": []} if method.endswith("/list") else {"thread": {"id": SESSION, "cwd": str(root)}})), \
                 mock.patch.object(module, "current_session_children", return_value=[row]), \
                 mock.patch.object(module, "_queue_target_from_rows", return_value=SESSION), \
                 mock.patch.object(module.codex_queue_delivery, "DeliverySession", side_effect=Session), \
                 mock.patch("peer_obligations.retain_registered_completion",
                            return_value=True) as retain, \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=[
                     module.codex_queue_delivery.QueueDeliveryError("transport-timeout"),
                     {"status": "consumed", "turn_id": "turn-after-retry",
                      "turn_status": "completed"},
                 ]) as send:
                with mock.patch.object(module.pending_delivery.time, "time_ns", return_value=fixed_now):
                    with self.assertRaisesRegex(
                            module.codex_queue_delivery.QueueDeliveryError, "transport-timeout"):
                        module._native_queue_delivery_once(args, receipt, {attempt})
                pending = read(root, SESSION, delivery_id)
                self.assertEqual(pending["state"], "pending")
                self.assertNotIn("courier_retry", pending)
                retry_path = module.pending_delivery.courier_retry_path(
                    module.pending_delivery.record_path(root, SESSION, delivery_id)
                )
                retry = json.loads(retry_path.read_text(encoding="utf-8"))["retry"]
                self.assertEqual(retry["failure_count"], 1)

                with mock.patch.object(module.pending_delivery.time, "time_ns",
                                       return_value=fixed_now + 1_000_000):
                    with self.assertRaises(module.pending_delivery.PendingDeliveryError) as caught:
                        module._native_queue_delivery_once(args, receipt, {attempt})
                self.assertEqual(caught.exception.reason, "pending-delivery-retry-deferred")
                self.assertEqual(send.call_count, 1)
                self.assertEqual(read(root, SESSION, delivery_id)["attempts"], 1)

                with mock.patch.object(module.pending_delivery.time, "time_ns",
                                       return_value=retry["next_attempt_at_ns"] + 1):
                    result = module._native_queue_delivery_once(args, receipt, {attempt})
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(send.call_count, 2)
            retain.assert_called_once()
            self.assertEqual(send.call_args_list[0].kwargs["client_message_id"],
                             send.call_args_list[1].kwargs["client_message_id"])
            delivered = read(root, SESSION, delivery_id)
            self.assertEqual(delivered["state"], "acked")
            self.assertNotIn("courier_retry", delivered)

    # The ledger is mocked here; the registry that keep_claim reads does not exist.
    @mock.patch("dispatch_notice_state.keep_claim", new=lambda *_a, **_k: True)
    def test_queue_acceptance_uses_exact_id_and_restarts_only_while_pending(self) -> None:
        from types import SimpleNamespace

        module = load_completion_module()
        receipt = {"schema_version": 2, "state": "ready", "children": []}
        delivery_id = "delivery-ledger-one"
        delivery_material = "\0".join((
            "codex-native-queue-v1", SESSION, delivery_id,
        ))
        client_id = "delivery-" + hashlib.sha256(
            delivery_material.encode("utf-8")
        ).hexdigest()[:32]
        receipt_digest = module.pending_delivery._canonical_receipt_digest(receipt)
        item = {"id": "queue-item-1", "clientUserMessageId": client_id}
        row = SimpleNamespace(
            attempt_id="att-one", raw="terminal-row",
            metadata={"parent_sid": SESSION, "parent_harness": "codex",
                      "delivery_id": delivery_id,
                      "delivery_recipient_kind": "codex-native-queue",
                      "delivery_row_revision": "revision",
                      "delivery_receipt_digest": receipt_digest},
        )
        ledger_record = self._ledger_record(
            module, delivery_id, receipt, ["att-one"], revision="revision")
        args = SimpleNamespace(
            queue_socket=Path("/tmp/app-server.sock"),
            thread_id=SESSION,
            sealed_batch_id="batch-exact",
            jobs=Path("/tmp/jobs.log"),
            timeout=3.0,
            interval=0.01,
            delivery_retry_interval=0.01,
        )
        with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                "thread": {"id": SESSION, "cwd": "/tmp/repo"}}), \
             mock.patch.object(module, "current_session_children", return_value=[row]), \
             mock.patch.object(module.pending_delivery, "read", return_value=ledger_record), \
             mock.patch.object(module.pending_delivery, "claim", return_value=ledger_record) as claim, \
             mock.patch.object(module.pending_delivery, "release_claim") as release, \
             mock.patch.object(module.pending_delivery, "mark_sent_ambiguous") as ambiguous, \
             mock.patch.object(module.pending_delivery, "ack_received",
                               return_value={"state": "acked"}) as ack_received, \
             mock.patch.object(module.pending_delivery, "record_send"), \
             mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=[{
                 "status": "queued", "queued_submission_id": item["id"]},
                 {"status": "consumed", "turn_id": "turn-1", "turn_status": "completed"}]) as send, \
             mock.patch.object(module.codex_queue_delivery, "list_queue", side_effect=[[item], []]), \
             mock.patch.object(module.codex_queue_delivery,
                               "find_turn_by_client_message_id", return_value={"id": "turn-1",
                                                                                "status": "completed"}), \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed",
                               return_value={"id": "turn-1", "status": "completed"}), \
             mock.patch("peer_obligations.retain_registered_completion", return_value=True), \
             mock.patch.object(module.codex_queue_delivery, "_latest_turn_status", return_value="interrupted"), \
             mock.patch.object(module.codex_queue_delivery, "poll_owned_item") as restart, \
             mock.patch.object(module.time, "sleep"):
            result = module.deliver_to_native_queue(
                args, receipt, {"att-one"}
            )
        self.assertEqual(result["status"], "accepted")
        self.assertTrue(send.call_args.kwargs["client_message_id"].startswith("delivery-"))
        self.assertIn("AGENT_HARNESS_COMPLETION_V1", send.call_args.kwargs["message"])
        self.assertEqual(claim.call_count, 2)
        self.assertEqual(release.call_count, 2)
        ambiguous.assert_called_once()
        ack_received.assert_called_once()
        self.assertEqual(send.call_count, 1)
        restart.assert_not_called()  # Transport owns exact restart decisions.


    # The ledger is mocked here; the registry that keep_claim reads does not exist.
    @mock.patch("dispatch_notice_state.keep_claim", new=lambda *_a, **_k: True)
    def test_a_cleared_windows_successor_receives_the_item_while_claim_and_ack_stay_with_the_registered_parent(self) -> None:
        from types import SimpleNamespace

        module = load_completion_module()
        receipt = {"schema_version": 2, "state": "ready", "children": []}
        delivery_id = "delivery-ledger-one"
        client_id = "delivery-" + hashlib.sha256(
            "\0".join(("codex-native-queue-v1", SESSION, delivery_id)).encode("utf-8")).hexdigest()[:32]
        receipt_digest = module.pending_delivery._canonical_receipt_digest(receipt)
        row = SimpleNamespace(
            attempt_id="att-one", raw="terminal-row",
            metadata={"delivery_id": delivery_id, "delivery_recipient_kind": "codex-native-queue",
                      "delivery_row_revision": "revision", "delivery_receipt_digest": receipt_digest})
        ledger_record = self._ledger_record(
            module, delivery_id, receipt, ["att-one"], revision="revision")
        args = SimpleNamespace(queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
                               sealed_batch_id="batch-exact", jobs=Path("/tmp/jobs.log"), timeout=3.0,
                               interval=0.01, delivery_retry_interval=0.01)
        with mock.patch.object(module, "_queue_target_from_rows", return_value="successor-thread"), \
             mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                 "thread": {"id": "successor-thread", "cwd": "/tmp/repo"}}) as rpc, \
             mock.patch.object(module, "current_session_children", return_value=[row]), \
             mock.patch.object(module.pending_delivery, "read", return_value=ledger_record) as read, \
             mock.patch.object(module.pending_delivery, "claim", return_value=ledger_record) as claim, \
             mock.patch.object(module.pending_delivery, "release_claim"), \
             mock.patch.object(module.pending_delivery, "mark_sent_ambiguous"), \
             mock.patch.object(module.pending_delivery, "ack_received",
                               return_value={"state": "acked"}) as ack_received, \
             mock.patch.object(module.pending_delivery, "record_send"), \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=None) as consumed, \
             mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                               return_value={"status": "consumed", "turn_id": "turn-1",
                                             "turn_status": "completed"}) as send, \
             mock.patch("peer_obligations.retain_registered_completion", return_value=True):
            result = module.deliver_to_native_queue(args, receipt, {"att-one"})
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(rpc.call_args_list[0].args[2], {"threadId": "successor-thread"})
        self.assertEqual(send.call_args.kwargs["thread_id"], "successor-thread")
        self.assertEqual(send.call_args.kwargs["client_message_id"], client_id)       # the same stable id
        consumed.assert_not_called()    # what the old thread read is `keep_claim`'s to find (HandedOnQueueTest)
        self.assertEqual({call.args[1] for call in read.call_args_list}, {SESSION})
        self.assertEqual(claim.call_args.args[1], SESSION)
        self.assertEqual(ack_received.call_args.args[1], SESSION)

    def test_queue_target_uses_shared_observation_without_restoring_old_thread(self):
        import dispatch_seat_handover as handover
        module = load_completion_module()
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            self.assertEqual(module.queue_target(jobs, {"att-one"}, SESSION), SESSION)
            jobs.write_text("t\topen\t/w\t/w\tslug\tattempt_id=att-one,parent_sid=" + SESSION + "\n")
            self.assertEqual(module.queue_target(jobs, {"att-one"}, SESSION), SESSION)
            for sid, harness, state, expected in (("successor", "codex", "confirmed", "successor"),
                    ("claude-successor", "claude", "confirmed", ""), ("", "", "unreadable", "")):
                result = handover.RecipientResolution(sid, harness, state, SESSION, "codex")
                with mock.patch.object(handover, "resolve_recipient", return_value=result):
                    self.assertEqual(module.queue_target(jobs, {"att-one"}, SESSION), expected)

    # The ledger is mocked here; the registry that keep_claim reads does not exist.
    @mock.patch("dispatch_notice_state.keep_claim", new=lambda *_a, **_k: True)
    def test_accepted_send_is_not_repeated_during_history_outage(self) -> None:
        from types import SimpleNamespace

        module = load_completion_module()
        receipt = {"schema_version": 2, "state": "ready", "children": []}
        delivery_id = "delivery-ledger-one"
        delivery_material = "\0".join((
            "codex-native-queue-v1", SESSION, delivery_id,
        ))
        client_id = "delivery-" + hashlib.sha256(
            delivery_material.encode("utf-8")
        ).hexdigest()[:32]
        receipt_digest = module.pending_delivery._canonical_receipt_digest(receipt)
        item = {"id": "queue-item-1", "clientUserMessageId": client_id}
        row = SimpleNamespace(
            attempt_id="att-one", raw="terminal-row",
            metadata={"parent_sid": SESSION, "parent_harness": "codex",
                      "delivery_id": delivery_id,
                      "delivery_recipient_kind": "codex-native-queue",
                      "delivery_row_revision": "revision",
                      "delivery_receipt_digest": receipt_digest},
        )
        ledger_record = self._ledger_record(
            module, delivery_id, receipt, ["att-one"], revision="revision")
        args = SimpleNamespace(
            queue_socket=Path("/tmp/app-server.sock"),
            thread_id=SESSION,
            sealed_batch_id="batch-exact",
            jobs=Path("/tmp/jobs.log"),
            timeout=3.0,
            interval=0.01,
            delivery_retry_interval=0.01,
        )
        with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                "thread": {"id": SESSION, "cwd": "/tmp/repo"}}), \
             mock.patch.object(module, "current_session_children", return_value=[row]), \
             mock.patch.object(module.pending_delivery, "read", return_value=ledger_record), \
             mock.patch.object(module.pending_delivery, "claim", return_value=ledger_record) as claim, \
             mock.patch.object(module.pending_delivery, "release_claim") as release, \
             mock.patch.object(module.pending_delivery, "mark_sent_ambiguous") as ambiguous, \
             mock.patch.object(module.pending_delivery, "ack_received",
                               return_value={"state": "acked"}) as ack_received, \
             mock.patch.object(module.pending_delivery, "record_send"), \
             mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=[{
                 "status": "queued", "queued_submission_id": item["id"]},
                 {"status": "consumed", "turn_id": "turn-1", "turn_status": "completed"}]) as send, \
             mock.patch.object(module.codex_queue_delivery, "list_queue", side_effect=[[item], []]), \
             mock.patch.object(module.codex_queue_delivery,
                               "find_turn_by_client_message_id", side_effect=[
                                   module.codex_queue_delivery.QueueDeliveryError("history-unavailable"),
                                   module.codex_queue_delivery.QueueDeliveryError("history-unavailable"),
                                   {"id": "turn-1", "status": "completed"}]), \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed",
                               side_effect=[None, None, {"id": "turn-1", "status": "completed"}]), \
             mock.patch("peer_obligations.retain_registered_completion", return_value=True), \
             mock.patch.object(module.codex_queue_delivery, "_latest_turn_status", return_value="interrupted"), \
             mock.patch.object(module.codex_queue_delivery, "poll_owned_item", return_value={"pending": False, "started": False}) as restart, \
             mock.patch.object(module.time, "sleep"):
            result = module.deliver_to_native_queue(
                args, receipt, {"att-one"}
            )
        self.assertEqual(result["status"], "accepted")
        self.assertTrue(send.call_args.kwargs["client_message_id"].startswith("delivery-"))
        self.assertIn("AGENT_HARNESS_COMPLETION_V1", send.call_args.kwargs["message"])
        self.assertEqual(claim.call_count, 4)
        self.assertEqual(release.call_count, 4)
        self.assertEqual(ambiguous.call_count, 3)
        ack_received.assert_called_once()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(restart.call_count, 2)  # Consumed item absent, history temporarily unavailable.


    # The ledger is mocked here; the registry that keep_claim reads does not exist.
    @mock.patch("dispatch_notice_state.keep_claim", new=lambda *_a, **_k: True)
    def test_refused_transport_releases_its_exact_claim_before_returning(self) -> None:
        from types import SimpleNamespace

        module = load_completion_module()
        receipt = {"schema_version": 2, "state": "ready", "children": []}
        delivery_id = "delivery-ledger-one"
        delivery_material = "\0".join((
            "codex-native-queue-v1", SESSION, delivery_id,
        ))
        client_id = "delivery-" + hashlib.sha256(
            delivery_material.encode("utf-8")
        ).hexdigest()[:32]
        receipt_digest = module.pending_delivery._canonical_receipt_digest(receipt)
        item = {"id": "queue-item-1", "clientUserMessageId": client_id}
        row = SimpleNamespace(
            attempt_id="att-one", raw="terminal-row",
            metadata={"parent_sid": SESSION, "parent_harness": "codex",
                      "delivery_id": delivery_id,
                      "delivery_recipient_kind": "codex-native-queue",
                      "delivery_row_revision": "revision",
                      "delivery_receipt_digest": receipt_digest},
        )
        ledger_record = self._ledger_record(
            module, delivery_id, receipt, ["att-one"], revision="revision")
        args = SimpleNamespace(
            queue_socket=Path("/tmp/app-server.sock"),
            thread_id=SESSION,
            sealed_batch_id="batch-exact",
            jobs=Path("/tmp/jobs.log"),
            timeout=3.0,
            interval=0.01,
            delivery_retry_interval=0.01,
        )
        def claim_record(*_args, **kwargs):
            ledger_record.update(state="claimed", claim_owner=kwargs["claim_owner"],
                                 claim_deadline_ns=time.monotonic_ns() + 60_000_000_000)
            return dict(ledger_record)

        def refuse(*_args, **kwargs):
            kwargs["before_add"]()
            raise module.codex_queue_delivery.QueueDeliveryError("queue-start-refused")

        with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                "thread": {"id": SESSION, "cwd": "/tmp/repo"}}), \
             mock.patch.object(module, "current_session_children", return_value=[row]), \
             mock.patch.object(module.pending_delivery, "read", return_value=ledger_record), \
             mock.patch.object(module.pending_delivery, "claim", side_effect=claim_record) as claim, \
             mock.patch.object(module.pending_delivery, "read_submission_fence", return_value=None), \
             mock.patch.object(module.pending_delivery, "release_claim") as release, \
             mock.patch.object(module.pending_delivery, "mark_sent_ambiguous") as ambiguous, \
             mock.patch.object(module.pending_delivery, "ack") as ack, \
             mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                 side_effect=refuse):
            with self.assertRaisesRegex(module.codex_queue_delivery.QueueDeliveryError, "queue-start-refused"):
                module._native_queue_delivery_once(args, receipt, {"att-one"})
        release.assert_called_once()
        self.assertEqual(release.call_args.kwargs["claim_owner"], claim.call_args.kwargs["claim_owner"])
        ack.assert_not_called()

    def test_partial_ledger_ack_closes_the_same_batch_without_resending(self) -> None:
        from types import SimpleNamespace

        module = load_completion_module()
        receipt = {"schema_version": 2, "state": "ready", "children": []}
        ids = ["delivery-ledger-a", "delivery-ledger-b"]
        material = "\0".join(("codex-native-queue-v1", SESSION, *ids))
        client_id = "delivery-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
        rows = [SimpleNamespace(
            attempt_id=f"att-{index}", raw=f"row-{index}",
            metadata={"parent_sid": SESSION, "parent_harness": "codex",
                      "delivery_id": delivery_id,
                      "delivery_recipient_kind": "codex-native-queue",
                      "delivery_row_revision": "revision",
                      "delivery_receipt_digest": f"digest-{index}"},
        ) for index, delivery_id in enumerate(ids)]
        records = [{
            "delivery_id": delivery_id, "recipient_kind": "codex-native-queue",
            "attempt_ids": [f"att-{index}"], "receipt_digest": f"digest-{index}",
            "row_revisions": {f"att-{index}": "revision"},
            "state": "acked" if index == 0 else "sent-ambiguous",
            "acked_by": f"codex-native-queue:{client_id}" if index == 0 else None,
        } for index, delivery_id in enumerate(ids)]
        def read_record(_root, _thread, delivery_id):
            return dict(records[ids.index(delivery_id)])
        def ack_record(_root, _thread, delivery_id, **_kwargs):
            records[ids.index(delivery_id)].update(state="acked",
                                                   acked_by=f"codex-native-queue:{client_id}")
        args = SimpleNamespace(
            queue_socket=Path("/tmp/app-server.sock"), thread_id=SESSION,
            sealed_batch_id="batch-exact", jobs=Path("/tmp/jobs.log"),
            timeout=2.0, interval=0.01, delivery_retry_interval=0.01,
        )
        with mock.patch.object(module.codex_queue_delivery, "_rpc", return_value={
                 "thread": {"id": SESSION, "cwd": "/tmp/repo"}}), \
             mock.patch.object(module, "current_session_children", return_value=rows), \
             mock.patch.object(module.pending_delivery, "read", side_effect=read_record), \
             mock.patch.object(module.pending_delivery, "ack", side_effect=ack_record) as ack, \
             mock.patch.object(module.codex_queue_delivery, "send_at_least_once") as send:
            result = module.deliver_to_native_queue(args, receipt, {"att-0", "att-1"})
        self.assertEqual(result["status"], "accepted")
        ack.assert_called_once_with(
            args.jobs.resolve(strict=False).parent, SESSION, ids[1],
            acked_by=f"codex-native-queue:{client_id}",
            expected_states=("pending", "claimed", "sent-ambiguous"),
        )
        send.assert_not_called()

    def test_native_queue_takes_over_a_claim_made_before_a_reboot_at_once(self) -> None:
        module = load_completion_module()
        pending = module.pending_delivery
        for uptime_ahead, sends in ((0, 0), (80 * 3600 * 10**9, 1)):
            with self.subTest(uptime_ahead=uptime_ahead), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                jobs = root / "jobs.log"
                jobs.touch()
                receipt = {"schema_version": 1, "kind": "supervision",
                           "owner_attempt_id": "att-owner", "sealed_batch_id": "batch-exact"}
                delivery_id = "delivery-" + "a" * 32
                watcher_record(module, root, delivery_id, receipt)
                args = SimpleNamespace(queue_socket=root / "private.sock", jobs=jobs,
                    parent_session_id=SESSION, sealed_batch_id="batch-exact", interval=0.1)
                watcher = module.NoticeWatcher(args, {"att-owner"}, capability=None)
                with mock.patch.object(pending.time, "monotonic_ns",
                                       return_value=time.monotonic_ns() + uptime_ahead):
                    pending.claim(root, SESSION, delivery_id, claim_owner="old-notice",
                        lease_seconds=300, require_generation_proof=True,
                        live_recipient_generation=(SESSION, "1"), jobs=jobs)
                with mock.patch.object(module.notice_receipt, "validate_pending_record"), \
                     mock.patch.object(module.notice_receipt, "context", return_value={
                         "additionalContext": {"notice": {"value": "typed notice"}}}), \
                     mock.patch.object(module.notice_receipt, "gateway_delivery_id", return_value="notice-id"), \
                     mock.patch.object(module, "queue_target", return_value=SESSION), \
                     mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                         side_effect=native_add_result({"status": "queued"})) as send, \
                     mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=None), \
                     mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[]):
                    with contextlib.suppress(pending.PendingDeliveryError):
                        watcher._one(pending.record_path(root, SESSION, delivery_id))
                self.assertEqual(send.call_count, sends)

    def test_native_queue_notice_stays_unacked_while_exact_item_is_pending(self) -> None:
        module = load_completion_module()
        pending = module.pending_delivery
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "jobs.log"
            jobs.touch()
            receipt = {"schema_version": 1, "kind": "supervision",
                       "owner_attempt_id": "att-owner", "sealed_batch_id": "batch-exact"}
            delivery_id = "delivery-" + "a" * 32
            watcher_record(module, root, delivery_id, receipt)
            args = SimpleNamespace(queue_socket=root / "private.sock", jobs=jobs,
                parent_session_id=SESSION, sealed_batch_id="batch-exact", interval=0.1)
            watcher = module.NoticeWatcher(args, {"att-owner"}, capability=None)
            item = {"id": "queue-item", "clientUserMessageId": delivery_id}
            original = pending.claim(root, SESSION, delivery_id, claim_owner="old-notice",
                lease_seconds=30, require_generation_proof=True,
                live_recipient_generation=(SESSION, "1"), jobs=jobs)
            identity = pending.submission_fence_identity(original, SESSION)
            pending.prepare_submission_fence(root, SESSION, delivery_id,
                claim_owner="old-notice", expected_identity=identity)
            pending.record_submission_accepted(root, SESSION, delivery_id,
                claim_owner="old-notice", expected_identity=identity)
            raw_path = pending.record_path(root, SESSION, delivery_id)
            raw = json.loads(raw_path.read_text())
            raw["claim_deadline_ns"] = time.monotonic_ns() - 1
            raw_path.write_text(json.dumps(raw))
            # Exact already-pending observation invokes neither callback nor add.
            with mock.patch.object(module.notice_receipt, "validate_pending_record"), \
                 mock.patch.object(module.notice_receipt, "context", return_value={
                     "additionalContext": {"notice": {"value": "typed notice"}}}), \
                 mock.patch.object(module.notice_receipt, "gateway_delivery_id", return_value="notice-id"), \
                 mock.patch.object(module, "queue_target", return_value=SESSION), \
                 mock.patch.object(pending, "prepare_submission_fence", wraps=pending.prepare_submission_fence) as prepare, \
                 mock.patch.object(pending, "ack_received", wraps=pending.ack_received) as ack, \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                     side_effect=native_add_result({"status": "queued", "already_pending": True})) as send, \
                 mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=None), \
                 mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[item]):
                watcher._one(pending.record_path(root, SESSION, delivery_id))
            send.assert_called_once()
            self.assertEqual(send.call_args.args[:1], (args.queue_socket,))
            self.assertEqual(send.call_args.kwargs["thread_id"], SESSION)
            self.assertEqual(send.call_args.kwargs["client_message_id"], delivery_id)
            from dispatch_recipient_receipt import receipt_marker
            stored = pending.read(root, SESSION, delivery_id)
            self.assertEqual(send.call_args.kwargs["message"], "typed notice\n" + receipt_marker(stored, SESSION))
            self.assertFalse(send.call_args.kwargs["allow_add"])
            self.assertFalse(send.call_args.kwargs["retry_ambiguous"])
            self.assertTrue(send.call_args.kwargs["require_message_match"])
            prepare.assert_not_called()
            ack.assert_not_called()
            self.assertEqual(stored["state"], "sent-ambiguous")
            fence = pending.read_submission_fence(root, SESSION, delivery_id)
            self.assertEqual(fence["state"], "accepted")
            self.assertEqual(fence["attempt"], 1)

    def test_native_queue_notice_ack_requires_exact_consumed_message(self) -> None:
        module = load_completion_module()
        pending = module.pending_delivery
        for consumed in (None, {"id": "turn-exact", "status": "completed"}):
            with self.subTest(consumed=consumed is not None), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                jobs = root / "jobs.log"
                jobs.touch()
                delivery_id = "delivery-" + ("a" if consumed is None else "b") * 32
                receipt = {"schema_version": 1, "kind": "supervision",
                    "owner_attempt_id": "att-owner", "sealed_batch_id": "batch-exact"}
                record = watcher_record(module, root, delivery_id, receipt)
                args = SimpleNamespace(queue_socket=root / "private.sock", jobs=jobs,
                    parent_session_id=SESSION, sealed_batch_id="batch-exact", interval=0.1)
                with mock.patch.object(module.notice_receipt, "validate_pending_record"), \
                     mock.patch.object(module.notice_receipt, "context", return_value={
                         "additionalContext": {"notice": {"value": "exact notice body"}}}), \
                     mock.patch.object(module.notice_receipt, "gateway_delivery_id", return_value="notice-id"), \
                     mock.patch.object(module, "queue_target", return_value=SESSION), \
                     mock.patch.object(pending, "ack_received", wraps=pending.ack_received) as ack, \
                     mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                         side_effect=native_add_result({"status": "queued", "already_pending": True})), \
                     mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[]), \
                     mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=consumed) as observed:
                    module.NoticeWatcher(args, {"att-owner"}, capability=None)._one(
                        pending.record_path(root, SESSION, delivery_id))
                from dispatch_recipient_receipt import receipt_marker
                observed.assert_called_once_with(args.queue_socket, SESSION, delivery_id,
                    timeout=5.0, strict_history=True,
                    expected_message=(receipt_marker(record, SESSION),))
                if consumed is None:
                    ack.assert_not_called()
                    self.assertEqual(pending.read(root, SESSION, delivery_id)["state"], "sent-ambiguous")
                else:
                    ack.assert_called_once()
                    self.assertEqual(pending.read(root, SESSION, delivery_id)["state"], "acked")

    def test_notice_fence_write_failure_stops_before_queue_add(self) -> None:
        module = load_completion_module()
        pending = module.pending_delivery
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "jobs.log"
            jobs.touch()
            delivery_id = "delivery-" + "c" * 32
            receipt = {"schema_version": 1, "kind": "supervision",
                "owner_attempt_id": "att-owner", "sealed_batch_id": "batch-exact"}
            watcher_record(module, root, delivery_id, receipt)
            args = SimpleNamespace(queue_socket=root / "private.sock", jobs=jobs,
                parent_session_id=SESSION, sealed_batch_id="batch-exact", interval=0.1)
            queue_adds = []
            def queue_send(*_args, **kwargs):
                kwargs["before_add"]()
                queue_adds.append(kwargs["client_message_id"])
                return {"status": "queued", "already_pending": False}
            with mock.patch.object(module.notice_receipt, "validate_pending_record"), \
                 mock.patch.object(module.notice_receipt, "context", return_value={
                     "additionalContext": {"notice": {"value": "typed notice"}}}), \
                 mock.patch.object(module.notice_receipt, "gateway_delivery_id", return_value="notice-id"), \
                 mock.patch.object(module, "queue_target", return_value=SESSION), \
                 mock.patch.object(pending, "prepare_submission_fence",
                     side_effect=pending.PendingDeliveryError("delivery-persistence-refused", "forced")), \
                 mock.patch.object(pending, "mark_sent_ambiguous", wraps=pending.mark_sent_ambiguous) as ambiguous, \
                 mock.patch.object(pending, "ack_received", wraps=pending.ack_received) as ack, \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=queue_send) as send:
                module.NoticeWatcher(args, {"att-owner"}, capability=None)._one(
                    pending.record_path(root, SESSION, delivery_id))
            send.assert_called_once()
            self.assertEqual(queue_adds, [])
            ambiguous.assert_not_called()
            ack.assert_not_called()
            self.assertEqual(pending.read(root, SESSION, delivery_id)["state"], "pending")

    def test_notice_fence_survives_accepted_before_record_crash_and_new_watcher_reclaim(self) -> None:
        module = load_completion_module()
        pending = module.pending_delivery
        # Only explicit clock advances expire leases; durable I/O may exceed 10ms.
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                module.time, "monotonic_ns", return_value=time.monotonic_ns()) as clock:
            root = Path(tmp)
            jobs = root / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            delivery_id = "delivery-" + "a" * 32
            receipt = {
                "schema_version": 1, "kind": "supervision",
                "owner_attempt_id": "att-owner", "sealed_batch_id": "batch-exact",
            }

            def create_notice(selected_id, selected_receipt):
                return pending.create(
                    root, recipient_kind="codex-native-queue", recipient_key=SESSION,
                    delivery_id=selected_id, session_generation="1",
                    session_generation_supported="1", attempt_ids=["att-owner"],
                    parent_attempt_id="att-owner", route_id="rt-notice",
                    route_node="execute", receipt=selected_receipt,
                    receipt_digest=pending._canonical_receipt_digest(selected_receipt),
                    row_revisions={"att-owner": selected_receipt["sealed_batch_id"]},
                )

            create_notice(delivery_id, receipt)
            initial = pending.claim(
                root, SESSION, delivery_id, claim_owner="crashed-watcher",
                lease_seconds=0.01, require_generation_proof=True,
                live_recipient_generation=(SESSION, "1"), jobs=jobs,
                retry_context=f"{SESSION}:1:{SESSION}")
            initial_deadline = initial["claim_deadline_ns"]
            self.assertLess(clock.return_value, initial_deadline)
            fence_identity = pending.submission_fence_identity(initial, SESSION)
            pending.prepare_submission_fence(
                root, SESSION, delivery_id, claim_owner="crashed-watcher",
                expected_identity=fence_identity)
            accepted_adds = [delivery_id]  # The queue accepted after the durable pre-add fence.

            args = SimpleNamespace(
                queue_socket=Path("/tmp/app-server.sock"), jobs=jobs,
                parent_session_id=SESSION, sealed_batch_id="batch-exact",
                interval=0.1,
            )
            observed_calls = []
            current_delivery = []

            def queue_observation(*_args, **kwargs):
                observed_calls.append(kwargs)
                current_delivery.append(kwargs["client_message_id"])
                if kwargs["allow_add"]:
                    kwargs["before_add"]()
                    accepted_adds.append(kwargs["client_message_id"])
                    return {"status": "queued", "queued_submission_id": "queue-new",
                            "already_pending": False}
                raise module.codex_queue_delivery.QueueDeliveryError(
                    "queue-add-previously-unconfirmed", ambiguous=True)

            with mock.patch.object(module.notice_receipt, "validate_pending_record"), \
                 mock.patch.object(module.notice_receipt, "context", return_value={
                     "additionalContext": {"notice": {"value": "typed notice"}},
                 }), \
                 mock.patch.object(module.notice_receipt, "gateway_delivery_id",
                                   return_value="notice-id"), \
                 mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                                   side_effect=queue_observation), \
                 mock.patch.object(module.codex_queue_delivery, "list_queue",
                                   side_effect=lambda _socket, _thread_id, **_kw: [
                                       {"id": "queue-new",
                                        "clientUserMessageId": current_delivery[-1]}]), \
                 mock.patch.object(module, "queue_target", return_value=SESSION), \
                 mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=None):
                watcher = module.NoticeWatcher(args, {"att-owner"}, capability=None)
                clock.return_value = initial_deadline + 1
                watcher._one(pending.record_path(root, SESSION, delivery_id))
                self.assertEqual(pending.read_submission_fence(
                    root, SESSION, delivery_id,
                    expected_identity=fence_identity)["state"], "prepared")

                old_claim = pending.read(root, SESSION, delivery_id)
                clock.return_value = old_claim["claim_deadline_ns"] + 1
                module.NoticeWatcher(args, {"att-owner"}, capability=None)._one(
                    pending.record_path(root, SESSION, delivery_id))
                self.assertEqual(pending.read_submission_fence(
                    root, SESSION, delivery_id,
                    expected_identity=fence_identity)["state"], "prepared")

                new_id = "delivery-" + "b" * 32
                new_receipt = {**receipt, "sealed_batch_id": "batch-new-conflict"}
                create_notice(new_id, new_receipt)
                module.NoticeWatcher(args, {"att-owner"}, capability=None)._one(
                    pending.record_path(root, SESSION, new_id))
                self.assertEqual(pending.read_submission_fence(
                    root, SESSION, new_id,
                    expected_identity=pending.submission_fence_identity(
                        pending.read(root, SESSION, new_id), SESSION))["state"], "accepted")

            self.assertEqual(accepted_adds, [delivery_id, new_id])
            self.assertEqual(len(observed_calls), 3)
            self.assertFalse(observed_calls[0]["allow_add"])
            self.assertFalse(observed_calls[1]["allow_add"])
            self.assertTrue(observed_calls[2]["allow_add"])
            self.assertTrue(all(not call["retry_ambiguous"] for call in observed_calls))
            old_record = pending.read(root, SESSION, delivery_id)
            self.assertEqual(old_record["state"], "claimed")
            self.assertIsNone(old_record["acked_at_ns"])
            self.assertEqual(pending.read(root, SESSION, new_id)["state"], "sent-ambiguous")


class NativeQueueSiblingBatchTest(unittest.TestCase):
    """One ready sibling batch reaches the Codex queue as one message from any sidecar."""

    def setUp(self):
        self.module = load_completion_module()
        self.pending = self.module.pending_delivery
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.held = False
        self.sent: list[dict] = []
        self.ids: list[str] = []

    def _create(self, index, *, failure=False):
        attempt = f"att-{index:032x}"
        delivery_id = f"delivery-{index:032x}"
        child = {"attempt_id": attempt, "status": "done", "readiness": "ready",
                 "reason": "completed",
                 "required_action": "inspect-done-failure" if failure else "advance-completed",
                 "delivery_classification": "attention" if failure else "success"}
        receipt = {"schema_version": 2, "state": "ready", "children": [child],
                   "delivery_classification": child["delivery_classification"],
                   "job_registry": str(self.jobs.resolve()), "parent_attempt_id": PARENT}
        self.pending.create(
            self.root, recipient_kind="codex-native-queue", recipient_key=SESSION,
            delivery_id=delivery_id, session_generation="", session_generation_supported="0",
            attempt_ids=[attempt], parent_attempt_id=PARENT, route_id="rt-fixture",
            route_node="frame", receipt=receipt,
            receipt_digest=self.pending._canonical_receipt_digest(receipt),
            row_revisions={attempt: "revision"})
        self.ids.append(delivery_id)
        return attempt, delivery_id, receipt

    def _row(self, attempt, delivery_id, receipt):
        record = self.pending.read(self.root, SESSION, delivery_id)
        return SimpleNamespace(attempt_id=attempt, metadata={
            "delivery_id": delivery_id, "delivery_recipient_kind": "codex-native-queue",
            "delivery_row_revision": "revision",
            "delivery_receipt_digest": record["receipt_digest"]})

    def _resolve(self, jobs, record, *, recipient_key="", delivery_root=None, now_ns=None):
        receipt = record.get("receipt") or {}
        if receipt.get("delivery_classification") != "success":
            return None
        open_ids = []
        for delivery_id in self.ids:
            member = self.pending.read(self.root, SESSION, delivery_id)
            if (member and member["receipt"].get("delivery_classification") == "success"
                    and member["state"] not in {"acked", "expired", "rejected"}):
                open_ids.append(delivery_id)
        info = Path(jobs).stat()
        return {"delivery_ids": tuple(sorted(open_ids)), "held": self.held,
                "registry_path": str(jobs),
                "registry_signature": (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns),
                "seed_identity": (record["delivery_id"], record["receipt_digest"],
                                  tuple(record["attempt_ids"]), record["recipient_digest"])}

    def _run(self, members, *, current=None, queue_result=None, allow_enqueue=True, real_queue=None):
        """Run each sibling's own sidecar once, in order; return their results.

        ``real_queue``: the queue's own sender, with this socket and App Server, in place of a recorder."""
        rows = {attempt: self._row(attempt, delivery_id, receipt)
                for attempt, delivery_id, receipt in members}
        socket_path, rpc = real_queue or (Path("/tmp/app-server.sock"), lambda _path, method, *_a, **_k: (
            {"data": []} if method.endswith("/list") else {"thread": {"id": SESSION, "cwd": "/tmp/repo"}}))
        args = SimpleNamespace(queue_socket=socket_path, thread_id=SESSION,
                               jobs=self.jobs, timeout=2.0, delivery_retry_interval=0.01)
        queue_send = self.module.codex_queue_delivery.send_at_least_once

        def send(path, **kwargs):
            if real_queue:
                return queue_send(path, **kwargs)
            if kwargs.get("before_add"):
                kwargs["before_add"]()
            self.sent.append(kwargs)
            if queue_result is not None:
                return queue_result
            return {"status": "consumed", "turn_id": f"turn-{len(self.sent)}",
                    "turn_status": "completed"}

        results = []
        module = self.module
        with mock.patch.object(module.codex_queue_delivery, "_rpc", side_effect=rpc), \
             mock.patch.object(module, "current_session_children",
                               side_effect=lambda _jobs, _thread, attempts, _kind: [
                                   rows[a] for a in sorted(attempts)]), \
             mock.patch.object(module, "_queue_target_from_rows", return_value=SESSION), \
             mock.patch("dispatch_notice_state.resolve_delivery_batch", side_effect=self._resolve), \
             mock.patch("dispatch_notice_state.notice_is_current",
                        side_effect=current or (lambda record, jobs=None: True)), \
             mock.patch.object(self.pending, "_replacement_disposition", return_value=""), \
             mock.patch.object(module.codex_queue_delivery, "send_at_least_once",
                               side_effect=send), \
             mock.patch("peer_obligations.retain_registered_completion", return_value=True):
            for attempt, _delivery_id, receipt in members:
                try:
                    results.append(module._native_queue_delivery_once(
                        args, receipt, {attempt}, allow_enqueue=allow_enqueue))
                except self.pending.PendingDeliveryError as exc:
                    results.append(exc)
        return results

    def _states(self):
        return {delivery_id: (self.pending.read(self.root, SESSION, delivery_id) or {}).get("state")
                for delivery_id in self.ids}

    def test_24_ready_siblings_wake_the_parent_once_and_ack_every_record(self):
        members = [self._create(index) for index in range(24)]
        results = self._run(members)
        self.assertEqual(len(self.sent), 1)
        message = self.sent[0]["message"]
        self.assertEqual(self.module._batch_client_id(SESSION, [d for _a, d, _r in members]),
                         self.module.codex_queue_delivery.native_client_message_id(
                             SESSION, [d for _a, d, _r in members], batch=True))
        self.assertTrue(self.sent[0]["client_message_id"].startswith("delivery-"))
        self.assertEqual(sum(1 for line in message.splitlines()
                             if line.startswith("HEARTING_RECEIPT_V1")), 24)
        for _attempt, delivery_id, _receipt in members:
            self.assertIn("delivery_id=" + delivery_id, message)
        self.assertEqual(set(self._states().values()), {"acked"})
        self.assertTrue(all(isinstance(result, dict) and result["status"] == "accepted"
                            for result in results), results)
        print(f"batch24 emissions={len(self.sent)} wakes={len(self.sent)} chars={len(message)}")

    def test_a_held_batch_emits_nothing_and_keeps_every_record_pending(self):
        members = [self._create(index) for index in range(24)]
        self.held = True
        results = self._run(members)
        self.assertEqual(self.sent, [])
        self.assertTrue(all(isinstance(result, self.pending.PendingDeliveryError)
                            and result.detail == "batch-hold" for result in results), results)
        self.assertEqual(set(self._states().values()), {"pending"})
        self.assertEqual({self.pending.read(self.root, SESSION, delivery_id)["attempts"]
                          for delivery_id in self.ids}, {0})

    def test_a_failure_record_is_delivered_immediately_on_its_own(self):
        members = [self._create(index) for index in range(3)]
        failure = self._create(3, failure=True)
        self.held = True  # The success siblings are still held; the failure must not wait.
        results = self._run([failure])
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0]["message"].startswith("AGENT_HARNESS_COMPLETION_V1\n"))
        record = self.pending.read(self.root, SESSION, failure[1])
        followup = self.module.completion_followup_text(
            failure[2], jobs=str(self.jobs))
        self.assertEqual(self.sent[0]["message"], self.module.codex_queue_delivery.native_completion_body(
            SESSION, [record], failure[2], followup))
        self.assertEqual(results[0]["status"], "accepted")
        states = self._states()
        self.assertEqual(states[failure[1]], "acked")
        self.assertEqual({states[member[1]] for member in members}, {"pending"})

    def test_the_queue_gets_what_happened_first_and_knows_an_earlier_releases_message(self):
        """What the window shows first is what became of the work; one that waits from before that line is not sent again."""
        import notice_text
        for index, language in enumerate(("Korean", "English"), 1):
            with self.subTest(language=language), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                member = self._create(index, failure=True)
                attempt, delivery_id, receipt = member
                with self.jobs.open("a") as rows:
                    rows.write(f"2026-12-30T00:00:0{index}Z\tdone\t/r\t/w\tbutton-color\tattempt_id={attempt},"
                               "attempt_schema_version=2,worker_type=owner,dispatch_depth=1,note=dead-worker-fail,failure_class=fail,"
                               f"parent_sid={SESSION},parent_harness=codex,parent_completion_delivery=codex-native-queue\n")
                self._run([member])
                sent = self.sent[-1]
                line, under = sent["message"].split("\n", 1)
                self.assertEqual(line, {"Korean": "Hearting 알림 — 작업 실패: button-color",
                                        "English": "Hearting notice — Work failed: button-color"}[language])
                record = self.pending.read(self.root, SESSION, delivery_id)
                self.assertEqual(under, self.module.codex_queue_delivery.native_completion_body(
                    SESSION, [record], receipt, self.module.completion_followup_text(receipt, jobs=str(self.jobs)), first_line=False))
                for waiting, ours in ((sent["message"], True), (under, True), (line + " ?\n" + under, False)):
                    self.assertIs(sent["own_text"]([{"type": "text", "text": waiting}]), ours)
                self.assertEqual(notice_text.under_first_line(sent["message"]), under)

    def test_sent_blocked_notice_is_acknowledged_once_after_correct(self):
        from dispatch_contract import _route_module
        from dispatch_owner_input import OwnerInput, retained
        from route_identity import route_hash, route_id_from_hash
        member = self._create(uuid.uuid4().int, failure=True)
        attempt, delivery_id, _ = member
        route = {"work_request": {"text": "Choose the policy.", "owner_harness": "codex"}}
        route["route_hash"] = route_hash(route)
        route["route_id"] = route_id_from_hash(route["route_hash"])
        route_file = self.root / "route.json"
        route_file.write_text(json.dumps(route))
        self.jobs.write_text(
            f"now\topen\t{self.root}\t{self.root}\towner\tattempt_schema_version=2,dispatch_depth=1,"
            f"worker_type=owner,harness=codex,attempt_id={attempt},parent_sid={SESSION},"
            f"route_id={route['route_id']},route_hash={route['route_hash']},route_file={route_file},"
            "launch_started=1,note=dead-worker-blocked,failure_class=blocked\n")
        channel = OwnerInput(self.jobs, attempt, "fixture-owner", "codex-active-turn", lambda _: None)
        self.addCleanup(channel.close)
        self.assertTrue(channel.terminal_boundary())
        self.jobs.write_text(self.jobs.read_text().replace("\topen\t", "\tdone\t"))

        first = self._run([member], queue_result={"status": "queued"})[0]
        self.assertEqual(first["status"], "sent-ambiguous")
        queued = self.sent[0]
        self.assertIn("ask the person only what they must decide", queued["message"])
        self.assertTrue(queued["require_message_match"])

        answer = self.root / "answer.txt"
        answer.write_text("Use the approved policy.")
        cli = _route_module()
        with mock.patch.object(sys, "argv", ["capability-route.py", "correct", "--jobs", str(self.jobs),
                                            "--attempt-id", attempt, "--message-file", str(answer)]), \
             mock.patch.object(cli, "_continue_after_answer", side_effect=lambda _jobs, _aid, reply: reply), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(), 0)
        self.assertEqual([item["text"] for item in retained(self.jobs, attempt)], [answer.read_text()])

        queue = self.module.codex_queue_delivery
        def history(_path, _thread, client_id, *, expected_message, **_kwargs):
            self.assertEqual(client_id, queued["client_message_id"])
            content = [{"type": "text", "text": queued["message"]}]
            if not queue._peer_text_input(content, expected_message):
                raise queue.QueueDeliveryError("queue-peer-history-conflict")
            return {"id": "turn-consumed", "status": "completed",
                    "items": [{"type": "userMessage", "content": content}]}

        with mock.patch.object(queue, "_known_consumed", side_effect=history):
            result = self._run([member], allow_enqueue=False)[0]
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self._states()[delivery_id], "acked")
        self.assertEqual(len(self.sent), 1)
        acked = self.pending.read(self.root, SESSION, delivery_id)
        item = {"id": "queued-copy", "clientUserMessageId": queued["client_message_id"],
                "input": [{"type": "text", "text": queued["message"]}]}
        with mock.patch.object(queue, "list_queue", return_value=[item]), \
             mock.patch.object(queue, "delete_queue_item", return_value=True) as delete:
            self.assertTrue(queue.retire_acked_completion(
                self.root, self.root / "queue.sock", SESSION, acked, SESSION))
        self.assertEqual(delete.call_args.args[2], "queued-copy")

    def test_an_already_received_member_is_retired_without_a_second_emission(self):
        members = [self._create(index) for index in range(3)]
        received = members[1][1]
        results = self._run(members, current=lambda record, jobs=None:
                            record["delivery_id"] != received)
        self.assertEqual(len(self.sent), 1)
        message = self.sent[0]["message"]
        self.assertNotIn("delivery_id=" + received, message)
        self.assertEqual(sum(1 for line in message.splitlines()
                             if line.startswith("HEARTING_RECEIPT_V1")), 2)
        states = self._states()
        self.assertEqual(states[received], "rejected")
        self.assertEqual({states[m[1]] for m in (members[0], members[2])}, {"acked"})
        self.assertTrue(all(isinstance(result, dict) for result in results), results)
        # Replaying every sidecar finds nothing owed and emits nothing more.
        self._run(members)
        self.assertEqual(len(self.sent), 1)

    def test_a_batch_the_thread_read_closes_whatever_it_would_say_now(self):
        """The batch is known by its members' markers too, one whose parent has closed it since included."""
        queue = self.module.codex_queue_delivery
        _home, socket_path, _state, history, _rollout = _history_fixture()(self.root, thread_id=SESSION)
        members, waiting = [self._create(index) for index in range(3)], []

        def rpc(_path, method, params, **_kwargs):
            if method == "thread/queue/add":
                waiting.append(params)
                return {"queuedSubmission": {**params, "id": "item-1"}}
            return {"thread/read": {"thread": {"id": SESSION}},
                    "thread/queue/list": {"data": [{**item, "id": "item-1"} for item in waiting]}}.get(method, {"data": []})

        def closed_by_parent(_root, record, jobs=None):
            receipt = record["receipt"]
            record["receipt"] = {**receipt, "children": [
                {**child, "reason": "cancelled-by-parent"} for child in receipt["children"]]}

        run = functools.partial(self._run, members, real_queue=(socket_path, rpc))
        run()
        self.assertEqual((len(waiting), set(self._states().values()) & {"acked"}), (1, set()))
        item, = waiting
        text = item["input"][0]["text"]
        self.assertEqual(text.count("HEARTING_RECEIPT_V1 "), 3)
        with mock.patch("dispatch_completion_join.completion_followup_text", return_value="Wording of a later release."), \
             mock.patch("dispatch_notice_state.project_parent_close", side_effect=closed_by_parent), \
             mock.patch.object(self.pending.time, "time_ns", return_value=time.time_ns() + 60_000_000_000):
            self.assertNotEqual(queue.native_batch_unit_body(
                self.root, SESSION, [self.pending.read(self.root, SESSION, d) for d in self.ids]), text)
            run()
            self.assertEqual((len(waiting), set(self._states().values()) & {"acked"}), (1, set()), "still unread")
            waiting.clear()
            _write_history(history, SESSION, item["clientUserMessageId"], text)
            with mock.patch.object(self.pending.time, "time_ns", return_value=time.time_ns() + 180_000_000_000):
                run()
        self.assertEqual((waiting, set(self._states().values())), ([], {"acked"}))

    @contextlib.contextmanager
    def _thread(self, count=24):
        """``count`` siblings and a thread with a real conversation store and a small in-memory queue."""
        with tempfile.TemporaryDirectory() as tmp:
            self.root, self.ids = Path(tmp), []
            self.jobs = self.root / "jobs.log"
            self.jobs.write_text("")
            _home, socket_path, _state, history, rollout = _history_fixture()(self.root, thread_id=SESSION)
            members = [self._create(index) for index in range(count)]
            thread = SimpleNamespace(members=members, waiting=[], added=[], started=[], last="completed", rollout=rollout,
                                     lost=[], loses_add=False, list_fails=False)
            refused = self.module.codex_queue_delivery.QueueDeliveryError

            def rpc(_path, method, params, **_kwargs):
                if method == "thread/queue/list" and thread.list_fails:
                    raise refused("queue-rpc-transport-failed:thread/queue/list")
                if method == "thread/queue/add" and thread.loses_add:
                    # Taken by the thread at once, and its answer never came back.
                    thread.loses_add = False
                    thread.lost.append({**params, "id": "item-%d" % len(thread.added)}), thread.added.append(params)
                    raise refused("queue-websocket-closed", ambiguous=True)
                if method == "thread/queue/add":
                    thread.waiting.append({**params, "id": "item-%d" % len(thread.added)}), thread.added.append(params)
                    return {"queuedSubmission": thread.waiting[-1]}
                if method == "thread/queue/start":
                    thread.started.append(params["queuedSubmissionId"])
                    return {"turn": {"id": "turn-started"}}
                return {"thread/read": {"thread": {"id": SESSION}},
                        "thread/turns/list": {"data": [{"id": "turn-last", "status": thread.last}]},
                        "thread/queue/list": {"data": list(thread.waiting)}}[method]

            def look(limit, after, who=0):
                """One pass of one sibling's courier, ``after`` seconds from now, under this size limit."""
                with mock.patch.object(self.module, "QUEUE_BODY_LIMIT", limit), \
                     mock.patch.object(self.pending.time, "time_ns", return_value=time.time_ns() + after * 10**9):
                    return self._run([members[who]], real_queue=(socket_path, rpc))[0]

            def read(items=None):
                items = thread.waiting if items is None else items
                for item in items:
                    _write_history(history, SESSION, item["clientUserMessageId"], item["input"][0]["text"],
                                   turn="turn-" + item["id"])
                items.clear()

            def markers():
                return [line for part in thread.added for line in part["input"][0]["text"].split("\n")
                        if line.startswith("HEARTING_RECEIPT_V1 ")]
            thread.look, thread.read, thread.markers = look, read, markers
            yield thread

    WHOLE, PARTS = 15 * 1024, 4000  # size limits: 24 siblings fit one message, or need several

    def test_a_batch_that_would_now_be_split_is_not_sent_again(self):
        with self._thread() as thread:
            thread.look(self.WHOLE, 0)
            thread.look(self.PARTS, 120)
            self.assertEqual(len(thread.added), 1, "still unread, not sent in other parts")
            thread.read()
            result = thread.look(self.PARTS, 600)
            self.assertEqual((len(thread.added), set(self._states().values())), (1, {"acked"}))
            self.assertEqual((result["status"], result["reason"], result["client_user_message_id"]),
                             ("accepted", "native-receipt-settled", thread.added[0]["clientUserMessageId"]))

    def test_parts_that_would_now_be_one_batch_are_not_sent_again(self):
        with self._thread() as thread:
            thread.look(self.PARTS, 0)
            for attempt in range(12):  # what the first message did not carry goes out once
                thread.read()
                thread.look(self.WHOLE, 600 * (attempt + 1), who=-1)
            self.assertEqual(set(self._states().values()), {"acked"})
            self.assertEqual((len(thread.markers()), len(set(thread.markers()))), (24, 24))

    def test_a_batch_is_known_though_the_record_of_its_sending_or_reading_is_incomplete(self):
        def one_send_unrecorded(thread):
            record_send, calls = self.pending.record_send, []

            def record(*args, **kwargs):
                calls.append(args)
                if len(calls) == 5:
                    raise OSError("fixture write unavailable")
                return record_send(*args, **kwargs)
            with mock.patch.object(self.pending, "record_send", side_effect=record):
                thread.look(self.WHOLE, 0)
            thread.read()

        def only_one_acknowledged(thread):
            thread.look(self.WHOLE, 0)
            thread.read()
            ack_received, calls = self.pending.ack_received, []

            def ack(*args, **kwargs):
                calls.append(args)
                if len(calls) > 1:
                    raise OSError("fixture write unavailable")
                return ack_received(*args, **kwargs)
            with mock.patch.object(self.pending, "ack_received", side_effect=ack):
                thread.look(self.WHOLE, 120)
            self.assertEqual(sorted(self._states().values()).count("acked"), 1)

        for prepare in (one_send_unrecorded, only_one_acknowledged):
            for limit in (self.PARTS, self.WHOLE):
                with self.subTest(prepare.__name__, limit=limit), self._thread() as thread:
                    prepare(thread)
                    self.assertEqual(thread.look(limit, 600, who=1)["status"], "accepted")
                    self.assertEqual((len(thread.added), set(self._states().values())), (1, {"acked"}))

    @staticmethod
    def _edit_first_marker(item):
        """A person changed the end of the first marker of a waiting item."""
        lines = item["input"][0]["text"].split("\n")
        at = next(index for index, line in enumerate(lines) if line.startswith("HEARTING_RECEIPT_V1 "))
        lines[at] = lines[at][:-4] + ("0000" if not lines[at].endswith("0000") else "1111")
        item["input"] = [{"type": "text", "text": "\n".join(lines)}]
        return lines[at].split()[1]

    def test_a_waiting_copy_never_hides_what_the_thread_has_read(self):
        """The first add was taken and its answer lost, so the same id waits once more; that copy was edited."""
        for limit in (self.PARTS, self.WHOLE):
            with self.subTest(limit=limit), self._thread(40) as thread:
                thread.loses_add = True
                thread.look(self.WHOLE, 0)
                self.assertEqual((len(thread.added), len(thread.lost), len(thread.waiting)), (2, 1, 1))
                thread.read(thread.lost)
                self._edit_first_marker(thread.waiting[0])
                waiting = [dict(item) for item in thread.waiting]
                thread.last = "interrupted"
                self.assertEqual(thread.look(limit, 120)["status"], "accepted")
                self.assertEqual(list(self._states().values()), ["acked"] * 40)
                self.assertEqual((len(thread.added), thread.started, thread.waiting), (2, [], waiting))

    def test_what_the_thread_has_read_closes_while_its_queue_cannot_be_listed(self):
        for limit in (self.PARTS, self.WHOLE):
            with self.subTest(limit=limit), self._thread(40) as thread:
                thread.look(self.WHOLE, 0)
                thread.read()
                thread.list_fails, thread.last = True, "interrupted"
                self.assertEqual(thread.look(limit, 120)["status"], "accepted")
                self.assertEqual(list(self._states().values()), ["acked"] * 40)
                self.assertEqual((len(thread.added), thread.started), (1, []))

    def test_only_what_is_not_read_waits_for_a_queue_that_cannot_be_listed(self):
        with self._thread() as thread:
            thread.look(self.PARTS, 0)      # the first part went out, the others not yet
            thread.read()
            carried = len(thread.markers())
            thread.list_fails = True
            with self.assertRaisesRegex(self.module.codex_queue_delivery.QueueDeliveryError, "thread/queue/list"):
                thread.look(self.WHOLE, 120, who=-1)
            self.assertEqual((len(thread.added), list(self._states().values()).count("acked")), (1, carried))
            thread.list_fails = False
            for attempt in range(3):
                thread.look(self.WHOLE, 600 * (attempt + 1), who=-1)
                thread.read()
            self.assertEqual(set(self._states().values()), {"acked"})
            self.assertEqual((len(thread.added), len(thread.markers()), len(set(thread.markers()))), (2, 24, 24))

    def test_a_record_whose_marker_was_edited_is_not_sent_again(self):
        """Its message names it by the id; with another marker it is not its receipt, and not unsent either."""
        for read, limit in itertools.product((False, True), (self.PARTS, self.WHOLE)):
            with self.subTest(read=read, limit=limit), self._thread() as thread:
                thread.look(self.WHOLE, 0)
                edited = self._edit_first_marker(thread.waiting[0])
                if read:
                    thread.read()
                thread.last = "interrupted"
                with self.assertRaisesRegex(self.module.codex_queue_delivery.QueueDeliveryError, "conflict|mismatch"):
                    thread.look(limit, 120)
                self.assertEqual((len(thread.added), thread.started), (1, []))
                self.assertNotEqual(self._states()[edited], "acked")
                if read:
                    self.assertEqual(list(self._states().values()).count("acked"), 23)

    def test_a_waiting_batch_a_person_edited_is_never_started_or_sent_again(self):
        """Whether the conversation can be read now or lags behind, divided anew or not, member acknowledged or not."""
        for lags, limit, acked, edited in itertools.product((False, True), (self.PARTS, self.WHOLE), (False, True), (True, False)):
            with self.subTest(lags=lags, limit=limit, acked=acked, edited=edited), self._thread() as thread:
                thread.look(self.WHOLE, 0)
                item, = thread.waiting
                text = item["input"][0]["text"]
                if edited:
                    at = text.index("HEARTING_RECEIPT_V1 ")
                    text = text[:at] + "Please also summarize what remains.\n" + text[at:]
                    item["input"] = [{"type": "text", "text": text}]
                if acked:
                    self.pending.ack(self.root, SESSION, self.ids[3], acked_by="its own prompt",
                                     expected_states=("pending", "claimed", "sent-ambiguous"))
                if lags:
                    thread.rollout.write_text("\n")
                thread.last = "interrupted"
                thread.look(limit, 120)
                self.assertEqual((len(thread.added), [one["input"][0]["text"] for one in thread.waiting]), (1, [text]))
                self.assertEqual(thread.started, [] if edited else ["item-0"])
                self.assertEqual(sorted(self._states().values()).count("acked"), int(acked))

    def test_acceptance_of_a_larger_batch_does_not_hold_back_a_changed_unit(self):
        first, removed = self._create(0), self._create(1)
        queued = {"status": "queued", "queued_submission_id": "fixture-item"}
        self._run([first], queue_result=queued)
        self.assertEqual(len(self.sent), 1)
        self.assertIn(removed[1], self.sent[0]["message"])

        with mock.patch.object(self.pending.time, "time_ns", return_value=time.time_ns() + 60_000_000_000), \
             mock.patch.object(self.module.codex_queue_delivery, "native_history_unknown", return_value=True):
            self._run([first], queue_result=queued,
                      current=lambda record, jobs=None: record["delivery_id"] != removed[1])

        self.assertEqual(len(self.sent), 2)
        self.assertNotEqual(self.sent[0]["client_message_id"], self.sent[1]["client_message_id"])
        self.assertIn(first[1], self.sent[1]["message"])
        self.assertNotIn(removed[1], self.sent[1]["message"])
        self.assertEqual(self._states(), {first[1]: "pending", removed[1]: "rejected"})

    def test_all_acked_courier_dedupe_attempts_retirement_and_keeps_accepted_envelope(self):
        members = [self._create(index) for index in range(2)]
        first = self._run(members)
        self.assertTrue(all(isinstance(result, dict) and result["status"] == "accepted"
                            for result in first), first)
        with mock.patch.object(
                self.module.codex_queue_delivery, "retire_acked_completion",
                side_effect=self.module.codex_queue_delivery.QueueDeliveryError("unavailable")) as retire:
            results = self._run(members)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result["status"] == "accepted"
                            and result["deduplicated_by"] == "pending-delivery-ledger"
                            for result in results), results)
        self.assertEqual(retire.call_count, 2)
        self.assertEqual({(call.args[2], call.args[4]) for call in retire.call_args_list}, {(SESSION, SESSION)})
        self.assertEqual(
            {result["client_user_message_id"] for result in results},
            {self.module.codex_queue_delivery.native_client_message_id(SESSION, [record["delivery_id"] for record in call.args[3]])
             for call in retire.call_args_list})

    def test_acked_courier_retires_the_copy_worded_before_the_failure_kind_was_known(self):
        member = self._create(0, failure=True)
        self.assertEqual(self._run([member])[0]["status"], "accepted")
        old_body = self.sent[0]["message"]
        self.assertNotIn("Provider failure for", old_body)
        with self.jobs.open("a", encoding="utf-8") as jobs:
            jobs.write(f"now\tdone\t/r\t/w\tfailure\tattempt_id={member[0]},attempt_schema_version=2,"
                       "harness=codex,note=dead-runtime-error,provider_failure_kind=cyberPolicy\n")
        self.assertIn("was cyberPolicy.", self.module.completion_followup_text(member[2], jobs=str(self.jobs)))
        waiting = {"id": "waiting-copy", "clientUserMessageId": self.sent[0]["client_message_id"],
                   "input": [{"type": "text", "text": old_body}]}
        queue = self.module.codex_queue_delivery
        with mock.patch.object(queue, "list_queue", return_value=[waiting]), \
             mock.patch.object(queue, "delete_queue_item", return_value=True) as delete:
            result = self._run([member])[0]
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(result["deduplicated_by"], "pending-delivery-ledger")
        delete.assert_called_once()
        self.assertEqual(delete.call_args.args[1:], (SESSION, "waiting-copy"))

    def test_only_a_single_sibling_that_was_already_received_queues_nothing(self):
        member = self._create(0)
        results = self._run([member], current=lambda record, jobs=None: False)
        self.assertEqual(self.sent, [])
        self.assertEqual(results[0]["status"], "accepted")
        self.assertEqual(self._states()[member[1]], "rejected")

    def test_a_batch_owned_by_another_sidecar_stays_quiet_and_untouched(self):
        members = [self._create(index) for index in range(4)]
        with mock.patch("dispatch_notice_state.resolve_delivery_batch", side_effect=self._resolve), \
             mock.patch.object(self.pending, "_replacement_disposition", return_value=""):
            owned = self.pending.claim_ready_batch(
                self.root, SESSION, members[0][1], claim_owner="other-sidecar",
                lease_seconds=60.0, jobs=self.jobs)
        self.assertEqual(len(owned), 4)
        results = self._run(members[1:])
        self.assertEqual(self.sent, [])
        self.assertEqual({result["reason"] for result in results},
                         {"native-queue-batch-owned-elsewhere"})
        self.assertEqual({self.pending.read(self.root, SESSION, d)["claim_owner"]
                          for d in self.ids}, {"other-sidecar"})

    def test_a_batch_too_large_for_one_message_is_split_without_losing_a_record(self):
        members = [self._create(index) for index in range(24)]
        with mock.patch.object(self.module, "QUEUE_BODY_LIMIT", 4000):
            self._run(members)
        self.assertGreater(len(self.sent), 1)
        self.assertTrue(all(len(call["message"].encode("utf-8")) <= 4000 for call in self.sent))
        self.assertEqual(len({call["client_message_id"] for call in self.sent}), len(self.sent))
        delivered = [d for _a, d, _r in members
                     if any("delivery_id=" + d in call["message"] for call in self.sent)]
        self.assertEqual(len(delivered), 24)
        self.assertEqual(set(self._states().values()), {"acked"})




class ExpandedBatchAuthorityTest(unittest.TestCase):

    def case(self, mode, count=2, body_limit=None):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        from dispatch_notice_state import resolve_delivery_batch
        from route_identity import route_hash
        mod = load_completion_module()
        if body_limit is not None:
            mod.QUEUE_BODY_LIMIT = body_limit
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = root / 'jobs.log'
            sid = 'registered-parent'
            ids = []
            metas = []
            receipts = []
            for i in range(count):
                aid = f'att-review-{i}'
                did = f'delivery-{i:032x}'
                rid = f'rt-review-{i}'
                route = {'route_id': rid, 'parent_cycle_id': 'cycle-review-batch', 'nodes': [{'id': 'frame'}]}
                route['route_hash'] = route_hash(route)
                rp = root / (rid + '.json')
                rp.write_text(json.dumps(route))
                child = {'attempt_id': aid, 'status': 'done', 'readiness': 'ready', 'reason': 'terminal-complete', 'required_action': 'advance-completed', 'harness': 'codex', 'delivery_classification': 'success'}
                receipt = {'schema_version': 2, 'state': 'ready', 'parent_attempt_id': 'att-review-parent', 'job_registry': str(jobs), 'children': [child], 'delivery_classification': 'success'}
                record = pending.create(root, recipient_kind='codex-native-queue', recipient_key=sid, delivery_id=did, session_generation='', session_generation_supported='0', attempt_ids=[aid], parent_attempt_id='att-review-parent', route_id=rid, route_node='frame', receipt=receipt, receipt_digest=pending._canonical_receipt_digest(receipt), row_revisions={aid: 'revision'})
                meta = {'attempt_id': aid, 'attempt_schema_version': '2', 'execution_surface': 'registered-headless', 'launch_claimed': '1', 'launch_outcome': 'reaped-before-publish', 'dispatch_depth': '1', 'registered_worker': '1', 'worker_type': 'frame', 'parent_sid': sid, 'parent_harness': 'codex', 'harness': 'codex', 'parent_attempt_id': 'att-review-parent', 'route_file': str(rp), 'route_id': rid, 'route_hash': route['route_hash'], 'route_node': 'frame', 'delivery_intent': '1', 'delivery_intent_at_ns': str(time.monotonic_ns()), 'failure_class': 'pass', 'note': 'completed-marker', 'delivery_id': did, 'parent_completion_delivery': 'codex-native-queue', 'delivery_recipient_kind': 'codex-native-queue', 'delivery_row_revision': 'revision', 'delivery_receipt_digest': record['receipt_digest']}
                ids.append(did)
                metas.append(meta)
                receipts.append(receipt)
            jobs.write_text(''.join(('2026-10-25T00:00:00Z\tdone\t/fixture/repo\t/fixture/wt\tframe\t' + ','.join((k + '=' + v for k, v in meta.items())) + '\n' for meta in metas)))
            with mock.patch.dict(os.environ, {'AGENT_DISPATCH_JOBS': str(jobs), 'XDG_STATE_HOME': str(root / 'state')}, clear=False):
                getattr(handover, '_LINEAGE_GRAPH_CACHE', {}).clear()
                seen = []
                sent = []
                protected = {}

                def targets():
                    return [handover.effective_parent(meta, jobs) for meta in metas]

                def move(index):
                    folder = root / 'state/hearting/session-tidy/sessions'
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / 'explicit-away.jsonl').write_text(json.dumps({'event': 'handover', 'source': 'retire', 'harness': 'codex', 'sid': 'new-holder', 'from': {'harness': 'codex', 'sid': sid}, 'ts': 1, 'bindings': [handover.binding_of(jobs, metas[index])]}) + '\n')
                    snapshots = root / 'state/hearting/session-tidy/handover'
                    snapshots.mkdir(parents=True, exist_ok=True)
                    (snapshots / 'explicit-away.json').write_text(json.dumps({'schema': 1, 'seat': {'kind': 'pane', 'key': 'explicit-away'}, 'from': {'harness': 'codex', 'sid': sid}, 'bindings': [handover.binding_of(jobs, metas[index])]}))
                batch = resolve_delivery_batch(jobs, pending.read(root, sid, ids[0]), recipient_key=sid, delivery_root=root)
                self.assertFalse(batch['held'])
                self.assertEqual(set(batch['delivery_ids']), set(ids))
                self.assertEqual(targets(), [sid] * count)
                if mode == 'already-away':
                    move(1)
                    self.assertEqual(targets(), [sid, 'new-holder'])

                def mutate(index):
                    if mode.startswith('native-away') or mode.startswith('emit-away'):
                        move(index)
                    elif mode.startswith(('owner-', 'lease-', 'identity-')):
                        path = pending.record_path(root, sid, ids[index])
                        raw = json.loads(path.read_text())
                        if mode.startswith('owner-'):
                            raw['claim_owner'] = 'other-carrier'
                        elif mode.startswith('lease-'):
                            raw['claim_deadline_ns'] = True
                        else:
                            raw['row_revisions'] = {metas[index]['attempt_id']: 'changed'}
                        path.write_text(json.dumps(raw))
                        protected[index] = path.read_bytes()

                def keep(_r, _s, did, _record, _owner, **kw):
                    seen.append(did)
                    if mode == 'late-away' and did == ids[-1]:
                        move(0)
                    return True

                def send(_path, **kwargs):
                    if mode.startswith(('native-away', 'owner-', 'lease-', 'identity-')):
                        mutate(int(mode.rsplit('-', 1)[1]))
                    if kwargs.get('before_add'):
                        kwargs['before_add']()
                    sent.append(dict({k: v for k, v in kwargs.items() if not callable(v)}, actual_current_recipients=targets()))
                    return {'status': 'queued', 'queued_submission_id': 'fixture-queue-item'}
                args = SimpleNamespace(queue_socket=root / 'no-native.sock', thread_id=sid, jobs=jobs, timeout=2.0, delivery_retry_interval=0.01)
                with mock.patch.object(mod.codex_queue_delivery, '_rpc', return_value={'thread': {'id': sid, 'cwd': '/fixture/repo'}}), mock.patch.object(mod.codex_queue_delivery, 'send_at_least_once', side_effect=send), mock.patch('dispatch_notice_state.keep_claim', side_effect=keep):
                    try:
                        result = mod._native_queue_delivery_once(args, receipts[0], {metas[0]['attempt_id']})
                    except mod.CompletionError as exc:
                        result = {'refused': str(exc)}
                print(json.dumps({'mode': mode, 'real_batch_ids': list(batch['delivery_ids']), 'keep_order': seen, 'sends': sent, 'result': result, 'states': [pending.read(root, sid, d)['state'] for d in ids]}, sort_keys=True), flush=True)
                if mode == 'current':
                    self.assertEqual(len(sent), 1)
                    self.assertTrue(all((d in sent[0]['message'] for d in ids)))
                elif mode == 'already-away':
                    # A sibling handed on before the batch was read is not in it: only the rest is sent.
                    self.assertEqual([[d in item['message'] for d in ids] for item in sent], [[True, False]])
                    self.assertEqual(pending.read(root, sid, ids[1])['state'], 'pending')
                else:
                    self.assertEqual(sent, [], 'an expanded sibling batch must not send any member whose current recipient differs')
                    for index, did in enumerate(ids):
                        current = pending.read(root, sid, did)
                        self.assertIsNone(pending.read(root, 'new-holder', did))
                        if index in protected:
                            self.assertEqual(pending.record_path(root, sid, did).read_bytes(), protected[index])
                        else:
                            self.assertEqual(current['state'], 'pending')

    def test_future_unit_member_is_checked_before_first_native_add(self):
        self.case('native-away-23', count=24, body_limit=4000)

    def test_current_batch_positive(self):
        self.case('current')

    def test_an_already_reassigned_sibling_is_left_out_and_the_rest_is_sent(self):
        self.case('already-away')

    def test_later_member_check_cannot_leave_first_member_authority_stale(self):
        self.case('late-away')

    def test_singleton_and_four_member_positive(self):
        for count in (1, 4):
            with self.subTest(count=count):
                self.case('current', count)

    def test_every_member_at_native_boundary_and_mutable_claims(self):
        for kind in ('native-away', 'owner', 'lease', 'identity'):
            for index in (0, 1):
                with self.subTest(kind=kind, index=index):
                    self.case(kind + '-' + str(index))



def _notice_fixture():
    name = "codex_notice_store_fixture"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "utilities/peer_obligations.test.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


class QueuedCompletionFixture:
    """One completion on its way to a Codex thread.

    Real pending records, registry and seat ledger; only the App Server is a small in-memory one."""

    OLD, NEW = "thread-old", "thread-new"

    def setUp(self):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        from route_identity import route_hash
        self.module, self.pending, self.handover = load_completion_module(), pending, handover
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.jobs = self.root / "jobs.log"
        env = mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(self.jobs), "XDG_STATE_HOME": str(self.root / "state")})
        env.start(), self.addCleanup(env.stop)
        handover._LINEAGE_GRAPH_CACHE.clear()
        self.attempt, self.delivery = "att-handed", "delivery-" + "7" * 32
        route = {"route_id": "rt-handed", "nodes": [{"id": "one-shot"}]}
        route["route_hash"] = route_hash(route)
        path = self.root / "rt-handed.json"
        path.write_text(json.dumps(route))
        self.receipt = {"schema_version": 2, "state": "ready", "parent_attempt_id": "att-parent", "job_registry": str(self.jobs),
                        "delivery_classification": "success", "children": [{
                            "attempt_id": self.attempt, "status": "done", "readiness": "ready", "reason": "terminal-complete",
                            "required_action": "advance-completed", "harness": "codex", "delivery_classification": "success"}]}
        record = pending.create(
            self.root, recipient_kind="codex-native-queue", recipient_key=self.OLD, delivery_id=self.delivery,
            session_generation="", session_generation_supported="0", attempt_ids=[self.attempt], parent_attempt_id="att-parent",
            route_id="rt-handed", route_node="one-shot", receipt=self.receipt,
            receipt_digest=pending._canonical_receipt_digest(self.receipt), row_revisions={self.attempt: "revision"})
        self.meta = {
            "attempt_id": self.attempt, "attempt_schema_version": "2", "execution_surface": "registered-headless",
            "launch_claimed": "1", "launch_outcome": "reaped-before-publish", "dispatch_depth": "1", "registered_worker": "1",
            "worker_type": "owner", "parent_sid": self.OLD, "parent_harness": "codex", "harness": "codex",
            "parent_attempt_id": "att-parent", "route_file": str(path), "route_id": "rt-handed", "route_hash": route["route_hash"],
            "route_node": "one-shot", "delivery_intent": "1", "delivery_intent_at_ns": str(time.monotonic_ns()),
            "failure_class": "pass", "note": "completed-marker", "delivery_id": self.delivery,
            "parent_completion_delivery": "codex-native-queue", "delivery_recipient_kind": "codex-native-queue",
            "delivery_row_revision": "revision", "delivery_receipt_digest": record["receipt_digest"]}
        self.jobs.write_text("2026-12-22T00:00:00Z\tdone\t/repo\t/wt\towner\t" + ",".join(
            "%s=%s" % item for item in self.meta.items()) + "\n")
        self.queue, self.history = {self.OLD: [], self.NEW: []}, {self.OLD: {}, self.NEW: {}}
        self.refuse, self.unreadable, self.interrupted, self.started = set(), set(), False, []
        queue = self.module.codex_queue_delivery
        for name, value in (("_rpc", self.rpc), ("_known_consumed", self.known_consumed),
                            ("native_history_unknown", lambda _path, thread, _id, **_kw: thread in self.unreadable),
                            ("received_texts", lambda _path, thread, delivery: [
                                text for text in self.history[thread].values()
                                if thread not in self.unreadable and delivery in text])):
            patch = mock.patch.object(queue, name, value)
            patch.start(), self.addCleanup(patch.stop)

    def rpc(self, _path, method, params, **_kwargs):
        thread = params["threadId"]
        if (method, thread) in self.refuse:
            raise self.module.codex_queue_delivery.QueueDeliveryError("queue-rpc-refused:%s:-32600:unavailable" % method)
        if method == "thread/read":
            return {"thread": {"id": thread, "cwd": "/repo"}}
        if method == "thread/queue/list":
            return {"data": list(self.queue[thread])}
        if method == "thread/queue/add":
            item = dict(params, id="item-%s-%d" % (thread, len(self.queue[thread])))
            self.queue[thread].append(item)
            return {"queuedSubmission": item}
        if method == "thread/queue/delete":
            kept = [item for item in self.queue[thread] if item["id"] != params["queuedSubmissionId"]]
            deleted, self.queue[thread] = len(kept) < len(self.queue[thread]), kept
            return {"deleted": deleted}
        if method == "thread/queue/start":
            self.started.append(params["queuedSubmissionId"])
            return {"turn": {"id": "turn-started"}}
        if method == "thread/turns/list" and self.interrupted:
            return {"data": [{"id": "turn-cut", "status": "interrupted"}]}
        return {"data": []}

    def known_consumed(self, _path, thread, client_id, *, expected_message=None, **_kwargs):
        if thread in self.unreadable:
            return None
        content = [{"type": "text", "text": self.history[thread].get(client_id)}]
        if not self.module.codex_queue_delivery._peer_text_input(content, expected_message):
            return None
        return {"id": "turn-" + thread, "status": "completed", "items": [
            {"type": "userMessage", "clientId": client_id, "content": content}]}

    def reads(self, thread):
        """The thread goes idle and takes everything in its queue."""
        for item in self.queue[thread]:
            self.history[thread][item["clientUserMessageId"]] = item["input"][0]["text"]
        self.queue[thread] = []

    def observer(self, seconds=0.4):
        """A courier process of its own (one a time budget or a release replaced), for a few passes."""
        args = SimpleNamespace(queue_socket=self.root / "app.sock", thread_id=self.OLD, jobs=self.jobs, timeout=seconds,
                               delivery_retry_interval=0.05)
        with mock.patch.object(self.module.codex_queue_delivery, "DeliverySession", lambda *_a, **_k: mock.Mock()):
            return self.module.deliver_to_native_queue(args, self.receipt, {self.attempt})

    def hand_on(self, source=OLD, target=NEW):
        seat = self.handover._assignment_seat("codex", target)
        self.handover._append_transition_row(seat, {
            "ts": time.time(), "harness": "codex", "sid": target, "event": "handover", "source": "assign",
            "from": {"harness": "codex", "sid": source}, "bindings": [self.handover.binding_of(self.jobs, self.meta)]})
        self.assertEqual(self.handover.effective_parent(self.meta, self.jobs), target)

    def got(self):
        """How many copies each thread has read or will read."""
        return tuple(len(self.queue[thread]) + len(self.history[thread]) for thread in (self.OLD, self.NEW))

    def state(self):
        return self.pending.read(self.root, self.OLD, self.delivery)["state"]

    def send_event(self):
        record = self.pending.read(self.root, self.OLD, self.delivery)
        return record[self.pending.TIMESTAMP_PROVENANCE_FIELD]["last_send_event_id"]

    def write_legacy_send_event(self, thread):
        client_id = self.queue[thread][0]["clientUserMessageId"]
        self.pending.record_send(self.root, self.OLD, self.delivery, event_id=client_id,
                                 source=self.module.codex_queue_delivery.COMPLETION_QUEUE_ACCEPTED)


def _history_fixture():
    """`native_fixture` of the queue's own tests: a Codex home whose conversation store the real reader reads."""
    import codex_queue_delivery
    name = "codex_native_history_fixture"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "utilities/codex_queue_delivery.test.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        sys.modules["codex_queue_delivery"] = codex_queue_delivery
    return sys.modules[name].native_fixture


def _write_history(history_path, thread, client_id, text, turn="turn-read"):
    with contextlib.closing(sqlite3.connect(history_path)) as history, history:
        ordinal = history.execute("SELECT COUNT(*) FROM thread_items").fetchone()[0] + 1
        history.execute("INSERT OR IGNORE INTO thread_turns VALUES (?, ?, 'completed')", (thread, turn))
        history.execute("INSERT INTO thread_items VALUES (?, ?, ?, ?, 'userMessage', ?)", (
            thread, turn, "item-%d" % ordinal, json.dumps({
                "type": "userMessage", "clientId": client_id,
                "content": [{"type": "text", "text": text, "text_elements": []}]}), ordinal))


def _other_digest(text):
    """``text`` with its receipt marker bound to another identity of the same delivery."""
    head, marker = text.rsplit("\n", 1)
    return head + "\n" + marker[:-4] + ("0000" if not marker.endswith("0000") else "1111")


class KnownByItsMarkerTest(QueuedCompletionFixture, unittest.TestCase):
    """12-30: a completion the thread had read was looked for 4,524 times. A later turn of its route had since added a
    line to the text Hearting made again to compare, so it never was the same text.

    The thread's conversation is a real Codex store, read by the real reader."""

    def setUp(self):
        import codex_queue_delivery as queue
        real = {name: getattr(queue, name) for name in ("_known_consumed", "native_history_unknown", "received_texts")}
        super().setUp()
        for name, value in real.items():
            patch = mock.patch.object(self.module.codex_queue_delivery, name, value)
            patch.start(), self.addCleanup(patch.stop)
        _home, self.socket, _state, self.history_path, _rollout = _history_fixture()(self.root, thread_id=self.OLD)
        # A unit route's finished turn, whose notice carries the summary the runtime sealed.
        import work_intent
        from dispatch_terminal_commit import terminal_slot
        from route_identity import route_hash
        path = Path(self.meta["route_file"])
        route = {**json.loads(path.read_text()), "artifact_root": str(self.root / "artifacts")}
        route["route_hash"] = route_hash({key: value for key, value in route.items() if key != "route_hash"})
        path.write_text(json.dumps(route))
        slot = terminal_slot(self.root / "artifacts", "rt-handed", self.attempt)
        slot.mkdir(parents=True)
        (slot / work_intent.SUMMARY_NAME).write_text(work_intent.summary_heads()[0] + " fixture · route rt-handed\n")
        self.meta.update(route_hash=route["route_hash"], capability="unit", worker_type="review",
                         workflow_completion="runtime-v1", launch_started="1")
        self.write_rows(self.meta)

    def write_rows(self, *rows):
        self.jobs.write_text("".join("2026-12-22T00:00:00Z\tdone\t/repo\t/wt\tunit\t" + ",".join(
            "%s=%s" % item for item in row.items()) + "\n" for row in rows))

    def observer(self, seconds=0.4):
        args = SimpleNamespace(queue_socket=self.socket, thread_id=self.OLD, jobs=self.jobs, timeout=seconds,
                               delivery_retry_interval=0.05)
        with mock.patch.object(self.module.codex_queue_delivery, "DeliverySession", lambda *_a, **_k: mock.Mock()):
            return self.module.deliver_to_native_queue(args, self.receipt, {self.attempt})

    def queued(self):
        """The one item the thread's queue holds after a first delivery."""
        self.observer()
        item, = self.queue[self.OLD]
        return item["clientUserMessageId"], item["input"][0]["text"]

    def reads(self, client_id, text):
        self.queue[self.OLD] = []
        _write_history(self.history_path, self.OLD, client_id, text)

    def attempts(self):
        return self.pending.read(self.root, self.OLD, self.delivery)["attempts"]

    def now(self):
        return self.module.completion_followup_text(self.receipt, jobs=str(self.jobs))

    def later_turn(self):
        self.write_rows(self.meta, {**self.meta, "attempt_id": "att-later", "continues_attempt_id": self.attempt,
                                    "turn": "2", "delivery_id": "delivery-" + "8" * 32})

    def reworded(self):
        import dispatch_completion_join
        for module in (self.module, dispatch_completion_join):
            patch = mock.patch.object(module, "completion_followup_text", lambda *_a, **_k: "Wording of a later release.")
            patch.start(), self.addCleanup(patch.stop)

    def test_what_the_thread_read_closes_at_the_first_look_whatever_the_notice_would_say_now(self):
        for change in (self.later_turn, self.reworded):
            with self.subTest(change=change.__name__):
                self.setUp()
                client_id, text = self.queued()
                self.assertIn(self.now(), text)
                self.reads(client_id, text)
                change()
                self.assertNotIn(self.now(), text, "the notice would be worded differently now")
                before = self.attempts()
                self.assertEqual(self.observer()["status"], "accepted")
                self.assertEqual((self.state(), self.queue[self.OLD]), ("acked", []))
                self.assertEqual(self.attempts(), before, "settled before another claim")

    def test_an_unread_item_worded_differently_now_is_neither_closed_nor_queued_again(self):
        client_id, text = self.queued()
        self.later_turn()
        self.assertNotEqual(self.observer()["status"], "accepted")
        self.assertNotEqual(self.state(), "acked")
        self.assertEqual([item["input"][0]["text"] for item in self.queue[self.OLD]], [text])
        self.reads(client_id, text)
        self.assertEqual(self.observer()["status"], "accepted")
        self.assertEqual((self.state(), self.queue[self.OLD]), ("acked", []))

    def test_a_restarted_courier_never_starts_an_item_a_person_edited(self):
        _client_id, text = self.queued()
        item, = self.queue[self.OLD]
        at = text.index("HEARTING_RECEIPT_V1 ")
        item["input"] = [{"type": "text", "text": text[:at] + "Please also summarize what remains.\n" + text[at:]}]
        self.interrupted = True
        self.assertNotEqual(self.observer(1.0)["status"], "accepted")   # several passes, none by the id alone
        self.assertEqual((self.started, self.queue[self.OLD]), ([], [item]))

    def test_a_restarted_courier_starts_an_interrupted_thread_on_hearting_s_own_text(self):
        self.queued()
        self.interrupted = True
        self.observer()
        self.assertTrue(self.started)
        self.assertEqual(len(self.queue[self.OLD]), 1)

    def test_the_courier_that_sent_an_item_starts_it_as_sent_and_not_as_edited(self):
        for edited in (False, True):
            with self.subTest(edited=edited):
                self.setUp()
                args = SimpleNamespace(queue_socket=self.socket, thread_id=self.OLD, jobs=self.jobs, timeout=2.0,
                                       delivery_retry_interval=0.05)

                def passes():
                    with mock.patch.object(self.module.codex_queue_delivery, "DeliverySession", lambda *_a, **_k: mock.Mock()):
                        thread = threading.Thread(target=self.module.deliver_to_native_queue,
                                                  args=(args, self.receipt, {self.attempt}))
                        thread.start()
                        deadline = time.monotonic() + 5
                        while not self.queue[self.OLD] and time.monotonic() < deadline:
                            time.sleep(0.01)
                        item, = self.queue[self.OLD]
                        self.later_turn()     # it would be worded differently now
                        if edited:
                            item["input"] = [{"type": "text", "text": item["input"][0]["text"].replace(
                                "HEARTING_RECEIPT_V1 ", "Do Y as well.\nHEARTING_RECEIPT_V1 ", 1)}]
                        self.interrupted = True
                        thread.join()
                passes()
                self.assertEqual((bool(self.started), len(self.queue[self.OLD])), (not edited, 1))

    def test_the_same_id_under_another_marker_closes_nothing_and_sends_nothing(self):
        client_id, text = self.queued()
        for other in (_other_digest(text), text.rsplit("\n", 1)[0], text.replace("HEARTING_RECEIPT_V1", "> HEARTING_RECEIPT_V1")):
            with self.subTest(end=other[-40:]):
                self.setUp()
                self.queued()
                self.reads(client_id, other)
                result = self.observer()
                self.assertEqual(result["reason"], "queue-peer-history-conflict")
                self.assertNotEqual(self.state(), "acked")
                self.assertEqual(self.queue[self.OLD], [])

    def test_a_persons_paste_of_the_notice_is_not_its_receipt(self):
        _client_id, text = self.queued()
        _write_history(self.history_path, self.OLD, "01a2ba0e-471f-73f1-8d3e-a795c203b8db", text)
        self.assertNotEqual(self.observer()["status"], "accepted")
        self.assertNotEqual(self.state(), "acked")
        self.assertEqual(len(self.queue[self.OLD]), 1, "Hearting's own copy still waits to be read")


class HandedOnQueueTest(QueuedCompletionFixture, unittest.TestCase):
    """`request --route` moves a route whose completion Codex already accepted into the sender's queue."""

    def test_an_unread_item_leaves_the_senders_queue_for_the_receivers(self):
        self.observer()
        self.assertEqual((self.got(), self.state() != "acked"), ((1, 0), True), "accepted by the sender's queue, not read")
        self.hand_on()
        self.observer()
        self.assertEqual(self.got(), (0, 1))
        self.reads(self.OLD), self.reads(self.NEW)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 1), "acked"))

    def test_an_item_the_sender_read_is_settled_and_sent_to_nobody(self):
        self.observer()
        self.reads(self.OLD)
        self.hand_on()
        self.assertEqual(self.observer()["status"], "accepted")
        self.assertEqual((self.got(), self.state()), ((1, 0), "acked"))

    def test_a_restarted_courier_does_not_queue_again_what_it_cannot_see_was_read(self):
        """Each update starts the couriers again; the history of a busy thread, or of a Codex home others can
        write, answered none of them, and the session read every open completion once more per restart."""
        self.observer()
        self.reads(self.OLD)
        queue = self.module.codex_queue_delivery
        with mock.patch.object(queue, "_known_consumed", lambda *_a, **_k: None), \
             mock.patch.object(queue, "native_history_unknown", lambda *_a, **_k: True, create=True):
            self.observer(), self.observer()
        self.assertEqual((self.got(), self.state() != "acked"), ((1, 0), True))
        self.assertEqual(self.observer()["status"], "accepted", "readable again")
        self.assertEqual((self.got(), self.state()), ((1, 0), "acked"))

    def test_a_restarted_courier_queues_again_what_a_readable_history_does_not_show(self):
        self.observer()
        self.queue[self.OLD] = []
        with mock.patch.object(self.module.codex_queue_delivery, "native_history_unknown",
                               lambda *_a, **_k: False, create=True):
            self.observer()
        self.assertEqual(self.got(), (1, 0))

    def test_successor_read_is_not_queued_again_during_a_history_outage(self):
        self.observer()
        original_event = self.send_event()
        self.unreadable.update((self.OLD, self.NEW))
        self.hand_on()
        self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 1), "pending"))
        self.assertNotEqual(self.send_event(), original_event)
        self.reads(self.NEW)

        self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 1), "pending"))
        self.unreadable.remove(self.NEW)
        self.assertEqual(self.observer()["status"], "accepted")
        self.assertEqual((self.got(), self.state()), ((0, 1), "acked"))

    def test_a_lost_successor_item_is_requeued_when_history_proves_absence(self):
        self.hand_on()
        self.observer()
        self.assertEqual(self.got(), (0, 1))
        self.queue[self.NEW].clear()
        self.unreadable.add(self.NEW)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 0), "pending"))

        self.unreadable.remove(self.NEW)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 1), "pending"))
        self.reads(self.NEW)
        self.assertEqual(self.observer()["status"], "accepted")
        self.assertEqual((self.got(), self.state()), ((0, 1), "acked"))

    def test_legacy_acceptance_still_holds_in_a_session_that_never_handed_on(self):
        self.observer()
        self.write_legacy_send_event(self.OLD)
        self.reads(self.OLD)
        self.unreadable.add(self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))
        self.unreadable.clear()
        self.assertEqual(self.observer()["status"], "accepted")

    def test_a_legacy_event_cannot_prove_which_session_accepted_after_handback(self):
        self.hand_on()
        self.observer()
        self.write_legacy_send_event(self.NEW)
        self.reads(self.NEW)
        self.unreadable.update((self.OLD, self.NEW))
        self.hand_on(self.NEW, self.OLD)
        self.observer()
        self.assertEqual(len(self.queue[self.OLD]), 1)

    def test_exact_pending_item_upgrades_a_successors_legacy_event(self):
        self.hand_on()
        self.observer()
        self.write_legacy_send_event(self.NEW)
        legacy_event = self.send_event()
        self.unreadable.add(self.NEW)
        self.observer()
        self.assertEqual(self.got(), (0, 1))
        self.assertNotEqual(self.send_event(), legacy_event)
        self.reads(self.NEW)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 1), "pending"))

    def test_withdrawal_reopens_an_earlier_queue_when_the_route_returns(self):
        self.observer()
        self.assertEqual(self.got(), (1, 0))
        original_event = self.send_event()
        self.hand_on()
        self.unreadable.update((self.OLD, self.NEW))
        self.refuse.add(("thread/queue/add", self.NEW))
        self.observer()
        self.assertEqual(self.got(), (0, 0))
        self.assertNotEqual(self.send_event(), original_event)
        self.hand_on(self.NEW, self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))

    def test_failed_withdrawal_write_preserves_the_item_for_handback(self):
        self.observer()
        original_event = self.send_event()
        self.hand_on()
        self.unreadable.update((self.OLD, self.NEW))
        self.refuse.add(("thread/queue/add", self.NEW))
        with mock.patch.object(self.pending, "record_send_withdrawal",
                               side_effect=OSError("fixture write unavailable")):
            self.observer()
        self.assertEqual(self.got(), (1, 0))
        self.assertEqual(self.send_event(), original_event)
        self.hand_on(self.NEW, self.OLD)
        self.reads(self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))

    def test_exit_right_after_native_delete_does_not_strand_a_handback(self):
        self.observer()
        original_event = self.send_event()
        self.hand_on()
        self.unreadable.update((self.OLD, self.NEW))
        queue = self.module.codex_queue_delivery

        def stop_after_delete(path, method, params, **kwargs):
            result = self.rpc(path, method, params, **kwargs)
            if method == "thread/queue/delete":
                self.assertTrue(result["deleted"])
                self.assertNotEqual(self.send_event(), original_event)
                raise KeyboardInterrupt
            return result

        with mock.patch.object(queue, "_rpc", stop_after_delete), \
             mock.patch("dispatch_recipient_receipt.release_unsubmitted_claim"):
            with self.assertRaises(KeyboardInterrupt):
                self.observer()
        self.assertEqual(self.got(), (0, 0))
        self.assertEqual(self.state(), "claimed")

        self.hand_on(self.NEW, self.OLD)
        abandoned_claim = self.pending.read(self.root, self.OLD, self.delivery)["claim_deadline_ns"]
        with mock.patch.object(self.pending.time, "monotonic_ns", return_value=abandoned_claim + 1):
            self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 0), "pending"))

        def history_recovers(*args, **kwargs):
            result = poll(*args, **kwargs)
            self.unreadable.discard(self.OLD)
            return result

        poll = queue.poll_owned_item
        with mock.patch.object(queue, "poll_owned_item", history_recovers):
            self.observer(1.2)
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))

    def test_failed_delete_confirmation_recovers_when_history_proves_absence(self):
        self.observer()
        self.hand_on()
        self.unreadable.update((self.OLD, self.NEW))
        self.refuse.add(("thread/queue/add", self.NEW))
        write = self.pending.record_send_withdrawal

        def fail_confirmation(*args, **kwargs):
            if kwargs.get("prepared_event") is not None:
                raise OSError("fixture write unavailable")
            return write(*args, **kwargs)

        with mock.patch.object(self.pending, "record_send_withdrawal", fail_confirmation):
            self.observer()
        self.assertEqual(self.got(), (0, 0))
        self.hand_on(self.NEW, self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 0), "pending"))
        self.unreadable.remove(self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))

    def test_late_add_response_cannot_restore_acceptance_of_a_withdrawn_item(self):
        from peer_steward_native import settle_received

        self.unreadable.update((self.OLD, self.NEW))
        self.refuse.add(("thread/queue/add", self.NEW))
        queue = self.module.codex_queue_delivery

        def hand_on_after_add(path, method, params, **kwargs):
            result = self.rpc(path, method, params, **kwargs)
            if method == "thread/queue/add" and params["threadId"] == self.OLD:
                self.hand_on()
                settle_received(self.jobs, self.attempt)
                self.assertEqual(self.got(), (0, 0))
            return result

        with mock.patch.object(queue, "_rpc", hand_on_after_add):
            self.observer()
        self.assertEqual(self.got(), (0, 0))
        self.hand_on(self.NEW, self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))

    def test_ambiguous_delete_rechecks_the_exact_queue_on_handback(self):
        self.observer()
        original_event = self.send_event()
        self.hand_on()
        self.unreadable.update((self.OLD, self.NEW))
        queue = self.module.codex_queue_delivery

        def lost_delete_result(path, method, params, **kwargs):
            if method == "thread/queue/delete":
                self.assertNotEqual(self.send_event(), original_event)
                raise queue.QueueDeliveryError("queue-websocket-timeout", ambiguous=True)
            return self.rpc(path, method, params, **kwargs)

        with mock.patch.object(queue, "_rpc", lost_delete_result):
            self.observer()
        self.assertEqual(self.got(), (1, 0))
        prepared_event = self.send_event()
        self.hand_on(self.NEW, self.OLD)
        self.observer()
        self.assertEqual(self.send_event(), prepared_event)
        self.reads(self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))

    def test_consumed_during_ambiguous_delete_is_not_queued_on_handback(self):
        self.observer()
        self.hand_on()
        self.unreadable.update((self.OLD, self.NEW))
        self.refuse.add(("thread/queue/add", self.NEW))
        queue = self.module.codex_queue_delivery

        def consume_during_delete(path, method, params, **kwargs):
            if method == "thread/queue/delete":
                self.reads(self.OLD)
                raise queue.QueueDeliveryError("queue-websocket-timeout", ambiguous=True)
            return self.rpc(path, method, params, **kwargs)

        with mock.patch.object(queue, "_rpc", consume_during_delete):
            self.observer()
        self.assertEqual(self.got(), (1, 0))
        self.hand_on(self.NEW, self.OLD)
        self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "pending"))
        self.unreadable.remove(self.OLD)
        self.assertEqual(self.observer()["status"], "accepted")
        self.assertEqual((self.got(), self.state()), ((1, 0), "acked"))

    def test_unconfirmed_add_does_not_supply_acceptance_evidence(self):
        self.hand_on()
        self.unreadable.add(self.NEW)
        queue = self.module.codex_queue_delivery

        def lost_reply(path, method, params, **kwargs):
            if method == "thread/queue/add":
                raise queue.QueueDeliveryError("queue-websocket-timeout", ambiguous=True)
            return self.rpc(path, method, params, **kwargs)

        with mock.patch.object(queue, "_rpc", lost_reply):
            self.observer()
        self.assertEqual((self.got(), self.state()), ((0, 0), "pending"))
        self.assertIsNone(self.send_event())
        self.observer()
        self.assertEqual(self.got(), (0, 1))

    def test_the_same_courier_moves_the_item_it_queued_itself(self):
        real, passes = self.module._native_queue_delivery_once, []

        def hand_on_after_the_first_pass(*args, **kwargs):
            passes.append(kwargs["allow_enqueue"])
            if len(passes) == 2:
                self.hand_on()
                kwargs["delivery_target"] = self.NEW
            return real(*args, **kwargs)
        with mock.patch.object(self.module, "_native_queue_delivery_once", hand_on_after_the_first_pass):
            self.observer(1.2)
        self.assertGreaterEqual(len(passes), 2)
        self.assertEqual((passes[0], passes[1], self.got()), (True, False, (0, 1)))

    def test_an_item_taken_at_that_moment_is_not_sent_as_well(self):
        self.observer()
        self.hand_on()
        real = self.rpc

        def read_first(path, method, params, **kwargs):
            if method == "thread/queue/delete":
                self.reads(self.OLD)
            return real(path, method, params, **kwargs)
        with mock.patch.object(self.module.codex_queue_delivery, "_rpc", read_first):
            self.observer()
        self.assertEqual((self.got(), self.state()), ((1, 0), "acked"))

    def test_a_queue_that_cannot_be_listed_never_loses_the_completion(self):
        self.observer()
        self.hand_on()
        self.refuse.add(("thread/queue/list", self.OLD))        # e.g. a cleared window's thread, no longer loaded
        self.observer()
        self.assertEqual(len(self.queue[self.NEW]), 1)

    def test_the_receivers_own_prompt_takes_it_out_of_the_senders_queue(self):
        """The receiver's prompt hook can carry the record before the courier's next pass."""
        import codex_queue_dispatch
        import dispatch_session_sweep as sweep
        self.observer()
        self.hand_on()
        records, _count = sweep.sweep_deliver(self.root, "codex-native-queue", self.NEW)
        self.assertEqual([record["delivery_id"] for record in records], [self.delivery])
        with mock.patch.object(codex_queue_dispatch, "resolve_queue_socket", return_value=self.root / "app.sock"), \
                mock.patch("codex_queue_delivery.DeliverySession") as session, \
                mock.patch("codex_queue_delivery._rpc", self.rpc):
            session.return_value.__enter__.return_value = None
            self.assertEqual(sweep.ack_delivered(self.root, self.NEW, records, acked_by="codex-native-prompt:" + self.NEW), 1)
        self.assertEqual((self.got(), self.state()), ((0, 0), "acked"), "nothing is left for the sender to read")


class NoticeWatcherIdentityTest(unittest.TestCase):
    """Actual notice writer/store/claim/fence and watcher at native effects and receipts."""
    setUp = _notice_fixture().ObligationStoreTest.setUp
    tearDown = _notice_fixture().ObligationStoreTest.tearDown
    notices = _notice_fixture().CanonicalNoticeJoinTest.notices
    parent_row = _notice_fixture().CanonicalNoticeJoinTest.parent_row
    edge = _notice_fixture().CanonicalNoticeJoinTest.edge
    duties = _notice_fixture().CanonicalNoticeJoinTest.duties
    courier = _notice_fixture().CanonicalNoticeJoinTest.courier

    def notice(self, *, inherited=False):
        """A stop of the job this observer waits for; ``inherited``: its route was handed on since."""
        import dispatch_seat_handover as handover
        import dispatch_supervision
        module = load_completion_module()
        sid = target = "watcher-original"
        meta = self.parent_row(sid, harness="codex", index=len(list(self.root.glob("rt-canonical-*.json"))))
        record, = dispatch_supervision.materialize(self.jobs, {meta["attempt_id"]}, reason="join-deadline")
        if inherited:
            target = "watcher-successor"
            self.hand_on(meta, sid, "codex", target)
        handover._LINEAGE_GRAPH_CACHE.clear()
        args = SimpleNamespace(jobs=self.jobs, parent_session_id=sid,
            sealed_batch_id="", queue_socket=self.root / "private.sock", interval=0.1)
        watcher = module.NoticeWatcher(args, {meta["attempt_id"]}, None)
        path = module.pending_delivery.record_path(self.root, sid, record["delivery_id"])
        return module, watcher, path, sid, target, meta

    def test_a_resolved_stop_does_not_arrive_from_the_queue_it_was_waiting_in(self):
        """12-31: the job had ended at 09:03, the notice was closed as resolved at 09:08, and its queued
        text still opened a turn at 09:28."""
        import codex_queue_delivery
        import codex_queue_dispatch
        import dispatch_session_sweep as sweep
        cases = (
            # closer, what happened to the queued item, whether it may still arrive
            ("sweep", "waiting", False),
            ("watcher", "waiting", False),
            ("sweep", "consumed", True),           # already read: nothing to take back
            ("sweep", "edited", True),             # a person's words in it are theirs
            ("sweep", "delete-refused", True),
            ("sweep", "delete-failed", True),
            ("sweep", "unreadable-queue", True),
            ("sweep", "no-item-id", True),         # the queue never named what it accepted
        )
        for closer, state, arrives in cases:
            with self.subTest(closer=closer, state=state):
                self.tearDown()
                self.setUp()
                module, watcher, path, sid, target, meta = self.notice()
                pending = module.pending_delivery
                mine = {"id": "item-person", "clientUserMessageId": "person-message",
                        "input": [{"type": "text", "text": "my own words"}]}
                other = {"id": "item-other", "clientUserMessageId": "delivery-" + "9" * 64,
                         "input": [{"type": "text", "text": "another notice"}]}
                queue, history, deletes = [mine, other], {}, []

                def rpc(_path, method, params, **_kwargs):
                    self.assertEqual(params["threadId"], target)
                    if method == "thread/queue/list":
                        if closed and (state == "unreadable-queue" or params.get("cursor")):
                            raise codex_queue_delivery.QueueDeliveryError("queue-endpoint-unavailable")
                        # Once closing, a further page exists: nothing is read past the notice's own.
                        return {"data": list(queue), "nextCursor": "further" if closed else None}
                    if method == "thread/queue/add":
                        item = {"id": "item-notice", "clientUserMessageId": params["clientUserMessageId"],
                                "input": params["input"]}
                        queue.append(item)
                        return {"queuedSubmission": {} if state == "no-item-id" else item}
                    if method == "thread/queue/delete":
                        deletes.append(params["queuedSubmissionId"])
                        if state == "delete-failed":
                            raise codex_queue_delivery.QueueDeliveryError("queue-websocket-timeout", ambiguous=True)
                        if state == "delete-refused":
                            return {"deleted": False}
                        kept = [item for item in queue if item["id"] != params["queuedSubmissionId"]]
                        deleted = len(kept) < len(queue)
                        queue[:] = kept
                        return {"deleted": deleted}
                    return {"data": [{"id": "turn-working", "status": "inProgress"}]}

                def turn_ends():
                    for item in queue:
                        history[item["clientUserMessageId"]] = item["input"][0]["text"]
                    queue.clear()

                def consumed(_path, _thread, client_id, **_kwargs):
                    return ({"id": "turn-read", "status": "completed"} if client_id in history else None)

                closed = False
                with mock.patch.object(codex_queue_delivery, "_rpc", side_effect=rpc), \
                     mock.patch.object(codex_queue_delivery, "_known_consumed", side_effect=consumed), \
                     mock.patch.object(codex_queue_dispatch, "resolve_queue_socket",
                                       return_value=watcher.args.queue_socket):
                    watcher._one(path)
                    self.assertEqual([item["clientUserMessageId"] for item in queue][2:], [path.stem],
                                     list(watcher.errors))
                    if state == "edited":
                        queue[2] = dict(queue[2], input=[{"type": "text", "text":
                                        queue[2]["input"][0]["text"] + "\nand please also check the logs"}])
                    # The job the notice was about ends while the notice still waits.
                    row = self.jobs.read_text().rstrip("\n").replace("\topen\t", "\tdone\t")
                    self.jobs.write_text(row + ",execution_surface=registered-headless,launch_claimed=1,"
                                         "launch_outcome=reaped-before-publish,failure_class=pass,"
                                         "note=completed-marker\n")
                    if state == "consumed":
                        turn_ends()
                    closed = True
                    later = time.monotonic_ns() + int(400 * 1e9)
                    if closer == "sweep":
                        self.assertEqual(sweep.sweep_deliver(
                            self.root, "codex-native-queue", sid, now_ns=later)[0], [])
                    else:
                        self.change(path, claim_deadline_ns=time.monotonic_ns() - 1)
                        pending.reclaim(self.root, sid, path.stem, now_ns=time.monotonic_ns())
                        watcher._one(path)
                    record = pending.read(self.root, sid, path.stem)
                    self.assertEqual((record["state"], record.get("expiry_reason")),
                                     ("rejected", "supervision-resolved"), list(watcher.errors))
                    turn_ends()
                self.assertEqual(path.stem in history, arrives)
                self.assertIn("person-message", history)
                self.assertIn(other["clientUserMessageId"], history)
                self.assertLessEqual(len(deletes), 1)   # one try, never a second

    def ordinary(self, sid, *, label="ordinary"):
        """A route-free notice of ``sid``, with the duty the runner carries it by."""
        meta = self.parent_row(sid, harness="codex", index=len(list(self.root.glob("rt-canonical-*.json"))))
        record, = self.notices("codex", sid, label=label, lineage={
            "kind": "attempt-parent", "harness": "codex", "session_id": sid, "attempt_id": meta["attempt_id"]})
        return meta, record

    @staticmethod
    def change(path, **changes):
        import dispatch_pending_delivery as pending
        record = json.loads(path.read_text())
        record.update(changes)
        path.write_text(json.dumps(record))
        # A replacement fixture includes its own valid existing metadata too;
        # stale sidecar binding would test corruption instead of identity CAS.
        for metadata_path in (pending.courier_retry_path(path), pending.courier_timeline_path(path)):
            if metadata_path.exists():
                metadata = json.loads(metadata_path.read_text())
                metadata["identity_digest"] = pending._courier_retry_identity_digest(record)
                metadata_path.write_text(json.dumps(metadata))
        return record

    def pair_away(self, meta, sid):
        self.hand_on(meta, sid, "claude", sid)

    def hand_on(self, meta, sid, harness, target):
        import dispatch_seat_handover as handover
        import session_tidy
        route, digest, node = handover.route_identity(meta)
        session_tidy._append_ledger_entry(session_tidy.Seat("pane", "watcher-binding"), {
            "schema": 1, "event": "handover", "source": "retire", "harness": harness,
            "from": {"harness": "codex", "sid": sid}, "sid": target, "ts": 2,
            "bindings": [{"jobs": str(self.jobs.resolve()), "route": route, "hash": digest,
                "node": node, "attempt": meta["attempt_id"], "parent": sid}]})
        handover._LINEAGE_GRAPH_CACHE.clear()

    def boundary(self, mutation, *, inherited=False, after=False, history=False):
        module, watcher, path, sid, target, meta = self.notice(inherited=inherited)
        pending = module.pending_delivery
        writes, admitted, mutated = [], [], []
        def mutate():
            value = json.loads(path.read_text())
            if mutation == "pair":
                self.pair_away(meta, sid)
            elif mutation == "terminal":
                self.change(path, state="rejected", expiry_reason="private-terminal")
            elif mutation == "fence":
                identity = pending.submission_fence_identity(value, target)
                pending.prepare_submission_fence(self.root, sid, value["delivery_id"],
                    claim_owner=watcher.owner, expected_identity=identity)
            else:
                changes = {
                    "route_id": {"route_id": "replacement-route"},
                    "route_node": {"route_node": "another-node"},
                    "lineage": {"lineage": [*value["lineage"], "replacement-lineage"]},
                    "row_revisions": {"row_revisions": {next(iter(value["attempt_ids"]), "unused"): "changed"}},
                    "session_generation": {"session_generation": "changed"},
                    "recipient_kind": {"recipient_kind": "claude-parent-runtime"},
                    "session_generation_supported": {"session_generation_supported": "0"},
                    "attempt_ids": {"attempt_ids": ["notice-replacement"]},
                    "parent_attempt_id": {"parent_attempt_id": "notice-replacement"},
                    "foreign": {"claim_owner": "foreign-owner"},
                    "expired": {"claim_deadline_ns": time.monotonic_ns() - 1},
                    "bool": {"claim_deadline_ns": True},
                    "float": {"claim_deadline_ns": float(time.monotonic_ns() + 10**12)},
                }[mutation]
                self.change(path, **changes)
            mutated.append(path.read_bytes())
        def send(*_args, **kwargs):
            # Capture from the actual claim before any mutation, not a scan row.
            original = pending.read(self.root, sid, path.stem)
            admitted.append(pending.received_ack_identity(original, sid, path.stem))
            if mutation != "none" and not after:
                mutate()
            kwargs["before_add"]()
            writes.append(kwargs)
            if mutation != "none" and after:
                mutate()
            return {"status": "queued" if history else "consumed", "turn_id": "exact-original"}
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=send), \
             mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[]), \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed",
                 return_value={"id": "exact-original", "status": "completed"}):
            watcher._one(path, storage_key=sid)
        current = pending.read(self.root, sid, path.stem)
        self.assertEqual(len(writes), int(mutation == "none" or after))
        if mutation == "none":
            self.assertEqual(current["state"], "acked")
            self.assertEqual(pending.received_ack_identity(current, sid, path.stem), admitted[0])
            self.assertEqual(writes[0]["thread_id"], target)
            from dispatch_recipient_receipt import receipt_marker_for_identity
            self.assertIn(receipt_marker_for_identity(path.stem, admitted[0]), writes[0]["message"])
            self.assertIsNone(pending.read(self.root, target, path.stem) if inherited else None)
        else:
            self.assertNotEqual(current["state"], "acked")
            # Exception/rejection/finally writers preserve changed, foreign,
            # terminal and fenced rows, including bytes outside public records.
            self.assertTrue(mutated, list(watcher.errors))
            if mutation == "pair":
                self.assertEqual(current["state"], "pending")
                self.assertIsNone(current["claim_owner"])
                self.assertEqual(pending.received_ack_identity(current, sid, path.stem), admitted[0])
            else:
                self.assertEqual(path.read_bytes(), mutated[-1])

    def test_a_stop_reaches_the_parent_or_whoever_holds_its_job_now(self):
        for inherited in (False, True):
            with self.subTest(inherited=inherited):
                self.boundary("none", inherited=inherited)

    def test_full_identity_changes_at_actual_callback_are_held(self):
        for field in ("route_id", "lineage", "session_generation", "session_generation_supported", "recipient_kind",
                      "route_node", "row_revisions", "attempt_ids", "parent_attempt_id"):
            with self.subTest(field=field):
                self.boundary(field)

    def test_claim_and_lease_changes_at_callback_are_held(self):
        for mutation in ("foreign", "expired", "bool", "float"):
            with self.subTest(mutation=mutation):
                self.boundary(mutation)

    def test_terminal_and_fence_mutations_keep_original_responsibility(self):
        for mutation in ("terminal", "fence"):
            with self.subTest(mutation=mutation):
                self.boundary(mutation)

    def test_same_sid_cross_harness_is_held(self):
        self.boundary("pair")

    def test_native_observation_mutation_is_seen_by_real_queue_helper(self):
        module, watcher, path, sid, target, _meta = self.notice()
        reads, adds = [], []
        def history(*_args, **_kwargs):
            reads.append(True)
            if len(reads) == 2:
                self.change(path, route_id="replacement-after-native-observations")
            return None
        def rpc(_path, method, params, **kwargs):
            adds.append(method)
            raise AssertionError("ineligible delivery reached native RPC")
        with mock.patch.object(module.codex_queue_delivery, "_known_consumed", side_effect=history), \
             mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[]), \
             mock.patch.object(module.codex_queue_delivery, "_latest_turn_status", return_value="completed"), \
             mock.patch.object(module.codex_queue_delivery, "_rpc", side_effect=rpc):
            watcher._one(path)
        self.assertEqual(len(reads), 2)
        self.assertEqual(adds, [])
        self.assertEqual(json.loads(path.read_text())["route_id"], "replacement-after-native-observations")

    def test_direct_consumed_and_strict_history_reject_replacement_identity(self):
        for history in (False, True):
            with self.subTest(history=history):
                self.boundary("route_id", after=True, history=history)

    def test_receipt_cas_preserves_concurrent_terminal(self):
        for history in (False, True):
            with self.subTest(history=history):
                self.boundary("terminal", after=True, history=history)

    def test_original_receipt_remains_valid_after_send_authority_changes(self):
        for history in (False, True):
            for change in ("expired", "foreign", "pair"):
                with self.subTest(history=history, change=change):
                    module, watcher, path, sid, _target, meta = self.notice()
                    original = []
                    def send(*_args, **kwargs):
                        original.append(module.pending_delivery.received_ack_identity(
                            module.pending_delivery.read(self.root, sid, path.stem), sid, path.stem))
                        kwargs["before_add"]()
                        if change == "pair":
                            self.pair_away(meta, sid)
                        else:
                            self.change(path, **({"claim_owner": "new-owner"} if change == "foreign"
                                else {"claim_deadline_ns": time.monotonic_ns() - 1}))
                        return {"status": "queued" if history else "consumed", "turn_id": "exact"}
                    with mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=send), \
                         mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[]), \
                         mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value={"id": "exact"}):
                        watcher._one(path)
                    value = module.pending_delivery.read(self.root, sid, path.stem)
                    self.assertEqual(value["state"], "acked")
                    self.assertEqual(module.pending_delivery.received_ack_identity(value, sid, path.stem), original[0])

    def test_ack_write_failure_restart_observes_original_fence_before_current_authority(self):
        module, watcher, path, sid, target, meta = self.notice(inherited=True)
        pending = module.pending_delivery
        admitted = []
        def consume(*_args, **kwargs):
            kwargs["before_add"]()
            admitted.append(kwargs)
            return {"status": "consumed", "turn_id": "exact-original"}
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=consume), \
             mock.patch.object(pending, "ack_received", side_effect=OSError("private ACK write failed")):
            watcher._one(path, storage_key=sid)
        self.assertEqual(len(admitted), 1)
        fence = pending.read_submission_fence(self.root, sid, path.stem)
        self.assertEqual(fence["target_thread_id"], target)
        self.assertEqual(fence["state"], "accepted")
        # Lose all current authority without altering original delivery identity.
        self.jobs.write_text("partial-registry")
        restart = module.NoticeWatcher(watcher.args, watcher.attempts, None)
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once") as send, \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value={"id": "exact-original"}) as history, \
             mock.patch.object(module, "queue_target", side_effect=AssertionError("historical ACK asked for current target")):
            self.assertIn((path, sid), restart._candidate_paths())
            restart._one(path, storage_key=sid)
        send.assert_not_called()
        history.assert_called_once_with(watcher.args.queue_socket, target, path.stem,
            timeout=5.0, strict_history=True, expected_message=admitted[0]["markers"])
        self.assertTrue(admitted[0]["message"].endswith("\n" + "\n".join(admitted[0]["markers"])))
        value = pending.read(self.root, sid, path.stem)
        self.assertEqual(value["state"], "acked")
        self.assertEqual(pending.received_ack_identity(value, sid, path.stem), fence["record_identity"])

    def test_old_body_never_acks_replacement_after_restart(self):
        module, watcher, path, sid, _target, _meta = self.notice()
        pending = module.pending_delivery
        def consume(*_args, **kwargs):
            kwargs["before_add"]()
            return {"status": "consumed", "turn_id": "exact-original"}
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=consume), \
             mock.patch.object(pending, "ack_received", side_effect=OSError("private ACK write failed")):
            watcher._one(path)
        self.change(path, route_id="replacement-after-restart")
        before = path.read_bytes()
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once") as send, \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value={"id": "old-turn"}) as history:
            module.NoticeWatcher(watcher.args, watcher.attempts, None)._one(path)
        self.assertEqual(path.read_bytes(), before)
        send.assert_not_called()
        history.assert_not_called()

    def test_prepared_accepted_and_ambiguous_fences_do_not_add_again(self):
        for state in ("prepared", "accepted", "ambiguous"):
            with self.subTest(state=state):
                module, watcher, path, sid, target, _meta = self.notice()
                pending = module.pending_delivery
                original = pending.claim(self.root, sid, path.stem, claim_owner="old-watcher", lease_seconds=30,
                    require_generation_proof=True, live_recipient_generation=(sid, "1"),
                    jobs=self.jobs, retry_context=f"{sid}:1:{target}")
                identity = pending.submission_fence_identity(original, target)
                pending.prepare_submission_fence(self.root, sid, path.stem,
                    claim_owner="old-watcher", expected_identity=identity)
                if state == "accepted":
                    pending.record_submission_accepted(self.root, sid, path.stem,
                        claim_owner="old-watcher", expected_identity=identity)
                elif state == "ambiguous":
                    pending.mark_sent_ambiguous(self.root, sid, path.stem, claim_owner="old-watcher")
                self.change(path, claim_deadline_ns=time.monotonic_ns() - 1)
                def observe(*_args, **kwargs):
                    self.assertFalse(kwargs["allow_add"])
                    raise module.codex_queue_delivery.QueueDeliveryError("queue-add-previously-unconfirmed", ambiguous=True)
                with mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=None), \
                     mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=observe) as send:
                    watcher._one(path)
                self.assertEqual(send.call_count, 1, list(watcher.errors))
                self.assertNotEqual(pending.read(self.root, sid, path.stem)["state"], "acked")
                self.assertNotEqual(pending.read(self.root, sid, path.stem)["state"], "pending")

    def test_real_queue_helper_writes_one_original_body_then_acks(self):
        module, watcher, path, sid, target, _meta = self.notice()
        adds = []
        def history(*_args, **kwargs):
            if not adds:
                return None
            self.assertTrue(module.codex_queue_delivery._peer_text_input(adds[0]["input"], kwargs["expected_message"]))
            return {"id": "exact-turn", "status": "completed"}
        def rpc(_path, method, params, **_kwargs):
            self.assertEqual(method, "thread/queue/add")
            adds.append(params)
            return {"queuedSubmission": {"id": "private-item"}}
        with mock.patch.object(module.codex_queue_delivery, "_known_consumed", side_effect=history), \
             mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[]), \
             mock.patch.object(module.codex_queue_delivery, "_latest_turn_status", return_value="completed"), \
             mock.patch.object(module.codex_queue_delivery, "_rpc", side_effect=rpc):
            watcher._one(path)
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["threadId"], target)
        self.assertEqual(adds[0]["clientUserMessageId"], path.stem)
        self.assertEqual(module.pending_delivery.read(self.root, sid, path.stem)["state"], "acked")

    def test_real_exact_already_pending_observation_skips_callback_and_add(self):
        module, watcher, path, sid, target, _meta = self.notice()
        pending = module.pending_delivery
        # A previously queued native body carries the generation from its real claim.
        original = pending.claim(self.root, sid, path.stem, claim_owner="prior-watcher",
            lease_seconds=30, require_generation_proof=True, live_recipient_generation=(sid, "1"), jobs=self.jobs)
        identity = pending.submission_fence_identity(original, target)
        pending.prepare_submission_fence(self.root, sid, path.stem,
            claim_owner="prior-watcher", expected_identity=identity)
        pending.record_submission_accepted(self.root, sid, path.stem,
            claim_owner="prior-watcher", expected_identity=identity)
        body, _legacy = watcher._native_notice_text(original, sid)
        item = {"id": "private-item", "clientUserMessageId": path.stem,
                "input": [{"type": "text", "text": body}]}
        self.change(path, claim_deadline_ns=time.monotonic_ns() - 1)
        with mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=None), \
             mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[item]), \
             mock.patch.object(module.codex_queue_delivery, "_latest_turn_status", return_value="completed"), \
             mock.patch.object(module.codex_queue_delivery, "_rpc") as rpc, \
             mock.patch.object(pending, "prepare_submission_fence", wraps=pending.prepare_submission_fence) as prepare:
            watcher._one(path)
        rpc.assert_not_called()
        prepare.assert_not_called()
        self.assertEqual(pending.read(self.root, sid, path.stem)["state"], "sent-ambiguous")
        self.assertEqual(pending.read_submission_fence(self.root, sid, path.stem)["record_identity"], identity["record_identity"])

    def test_expired_claim_is_not_renewed_by_ordinary_native_watcher(self):
        module, watcher, path, sid, _target, _meta = self.notice()
        writes = []
        def send(*_args, **kwargs):
            self.change(path, claim_deadline_ns=time.monotonic_ns() - 1)
            kwargs["before_add"]()
            writes.append(True)
            return {"status": "consumed"}
        with mock.patch.object(module.pending_delivery, "renew_unsubmitted_claim", return_value=None) as noop, \
             mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=send):
            watcher._one(path)
        noop.assert_not_called()
        self.assertEqual(writes, [])
        self.assertNotEqual(module.pending_delivery.read(self.root, sid, path.stem)["state"], "acked")

    def test_native_refusal_and_ambiguous_cleanup_preserve_original_snapshot(self):
        for ambiguous in (False, True):
            for mutation in ("identity", "owner", "terminal"):
                with self.subTest(ambiguous=ambiguous, mutation=mutation):
                    module, watcher, path, sid, _target, _meta = self.notice()
                    held = []
                    def send(*_args, **kwargs):
                        kwargs["before_add"]()
                        self.change(path, **({"route_id": "replacement-after-refusal"} if mutation == "identity"
                            else {"claim_owner": "foreign-owner"} if mutation == "owner"
                            else {"state": "rejected", "expiry_reason": "private-terminal"}))
                        held.append(path.read_bytes())
                        reason = ("queue-rpc-refused:thread/queue/add:-32600:private"
                                  if not ambiguous else "queue-timeout")
                        raise module.codex_queue_delivery.QueueDeliveryError(reason, ambiguous=ambiguous)
                    with mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=send):
                        watcher._one(path)
                    self.assertEqual(len(held), 1)
                    self.assertEqual(path.read_bytes(), held[0])

    def test_gateway_rejection_cleanup_does_not_adopt_replacement(self):
        module = load_completion_module()
        receipt = {"schema_version": 1, "kind": "human-gate", "owner_attempt_id": "att-owner",
                   "sealed_batch_id": "private-batch"}
        record = watcher_record(module, self.root, "delivery-" + "f" * 32, receipt,
                                carrier="codex-managed-gateway")
        path = module.pending_delivery.record_path(self.root, SESSION, record["delivery_id"])
        args = SimpleNamespace(jobs=self.jobs, parent_session_id=SESSION, sealed_batch_id="private-batch",
                               control_socket=self.root / "private-control.sock", interval=0.1)
        watcher = module.NoticeWatcher(args, {"att-owner"}, None)
        held = []
        def reject(*_args, **kwargs):
            self.change(path, route_id="replacement-before-rejection")
            held.append(path.read_bytes())
            return {"status": "rejected", "reason": "private-permanent-refusal"}
        with mock.patch.object(module, "negotiate_human_gate", return_value={"epoch": 1}), \
             mock.patch.object(module.notice_receipt, "validate_pending_record"), \
             mock.patch.object(module.notice_receipt, "gateway_delivery_id", return_value="private-gate"), \
             mock.patch.object(module, "gateway_request", side_effect=reject):
            watcher._one(path)
        self.assertEqual(len(held), 1)
        self.assertEqual(path.read_bytes(), held[0])

    def test_resolved_supervision_cleanup_uses_only_the_original_snapshot(self):
        for after_claim in (False, True):
            for replacement in (False, True):
                with self.subTest(after_claim=after_claim, replacement=replacement):
                    module = load_completion_module()
                    receipt = {"schema_version": 1, "kind": "supervision", "owner_attempt_id": "att-owner",
                               "sealed_batch_id": "private-batch"}
                    record = watcher_record(module, self.root,
                        "delivery-" + hashlib.sha256(f"{after_claim}:{replacement}".encode()).hexdigest(), receipt,
                        carrier="codex-managed-gateway")
                    path = module.pending_delivery.record_path(self.root, SESSION, record["delivery_id"])
                    args = SimpleNamespace(jobs=self.jobs, parent_session_id=SESSION, sealed_batch_id="private-batch",
                                           control_socket=self.root / "private-control.sock", interval=0.1)
                    watcher = module.NoticeWatcher(args, {"att-owner"}, None)
                    calls, held = [], []
                    def validate(*_args, **_kwargs):
                        calls.append(True)
                        if len(calls) == (2 if after_claim else 1):
                            if replacement:
                                self.change(path, route_id="replacement-before-resolution")
                                held.append(path.read_bytes())
                            raise ValueError("supervision-resolved")
                        return receipt
                    with mock.patch.object(module, "negotiate_human_gate", return_value={"epoch": 1}), \
                         mock.patch.object(module.notice_receipt, "validate_pending_record", side_effect=validate), \
                         mock.patch.object(module, "gateway_request") as send:
                        watcher._one(path)
                    send.assert_not_called()
                    self.assertEqual(len(calls), 2 if after_claim else 1)
                    if replacement:
                        self.assertEqual(path.read_bytes(), held[0])
                    else:
                        value = module.pending_delivery.read(self.root, SESSION, path.stem)
                        self.assertEqual(value["state"], "rejected")
                        self.assertEqual(value["expiry_reason"], "supervision-resolved")

    def look(self, module, watcher, *, consumed=None, send=None):
        """One pass of the watcher at a queue of its own; what it sent."""
        sent = []
        def add(*_args, **kwargs):
            kwargs["before_add"]()
            sent.append(kwargs)
            return {"status": "consumed", "turn_id": "exact-turn"}
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=send or add), \
             mock.patch.object(module.codex_queue_delivery, "list_queue", return_value=[]), \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=consumed):
            for path, storage in watcher._candidate_paths():
                watcher._one(path, storage_key=storage, record=watcher._files[path][1])
        return sent

    def test_an_ordinary_notice_is_left_to_the_runner_which_carries_it_once(self):
        for label in ("compute-run", "steward-check"):
            with self.subTest(label=label):
                sid = "watcher-ordinary-" + label
                meta, record = self.ordinary(sid, label=label)
                module = load_completion_module()
                watcher = module.NoticeWatcher(SimpleNamespace(jobs=self.jobs, parent_session_id=sid, interval=0.1,
                    sealed_batch_id="", queue_socket=self.root / "private.sock"), {meta["attempt_id"]}, None)
                path = module.pending_delivery.record_path(self.root, sid, record["delivery_id"])
                before = path.read_bytes()
                self.assertEqual(watcher._candidate_paths(), [])
                self.assertEqual(self.look(module, watcher), [])
                watcher._one(path, storage_key=sid)
                self.assertEqual(path.read_bytes(), before)
                duty, = self.duties(sid)
                with self.courier("codex", sid, receive=True) as sent:
                    _notice_fixture().peer_steward._reconcile_obligations(self.store, [duty])
                self.assertEqual(len(sent), 1)
                self.assertIn(record["delivery_id"], sent[0]["text"])

    def test_a_stop_another_carrier_holds_is_not_opened_again_until_its_lease_ends(self):
        module, watcher, path, sid, _target, _meta = self.notice()
        sibling = module.NoticeWatcher(watcher.args, {"att-still-running"}, None)
        pending = module.pending_delivery
        pending.claim(self.root, sid, path.stem, claim_owner="another-carrier", lease_seconds=300,
            require_generation_proof=True, live_recipient_generation=(sid, "1"), jobs=self.jobs)
        time.sleep(0.15)                                           # past the clock tick of that write
        opened, read_text = [], Path.read_text
        def counted(this, *args, **kwargs):
            if this == path:
                opened.append(this)
            return read_text(this, *args, **kwargs)
        with mock.patch.object(Path, "read_text", counted):
            for one in (watcher, sibling):
                self.look(module, one)
                opened.clear()
                for _pass in range(4):
                    self.assertEqual(self.look(module, one), [])
                self.assertEqual(opened, [])
        self.change(path, claim_deadline_ns=time.monotonic_ns() - 1)
        copy = path.with_name("written-anew")                      # as every writer does: a new file in its place
        copy.write_bytes(path.read_bytes())
        copy.replace(path)
        self.assertEqual(len(self.look(module, watcher)), 1, list(watcher.errors))
        self.assertEqual(pending.read(self.root, sid, path.stem)["state"], "acked")

    def test_a_lease_that_runs_out_unchanged_is_taken_at_the_next_look(self):
        module, watcher, path, sid, _target, _meta = self.notice()
        module.pending_delivery.claim(self.root, sid, path.stem, claim_owner="another-carrier", lease_seconds=1.5,
            require_generation_proof=True, live_recipient_generation=(sid, "1"), jobs=self.jobs)
        self.assertEqual(self.look(module, watcher), [])
        time.sleep(1.6)
        self.assertEqual(len(self.look(module, watcher)), 1, list(watcher.errors))

    def test_running_watchers_never_hold_a_windows_ordinary_notices_and_the_runner_sends_them(self):
        # 12-30: four watchers of one open window took 28 notices in turns, five minutes at a time, none sent;
        # the runner cannot send what another carrier holds.
        sid = "watched-window"
        records = [self.ordinary(sid, label=f"waiting-{number}")[1] for number in range(3)]
        module = load_completion_module()
        paths = [module.pending_delivery.record_path(self.root, sid, record["delivery_id"]) for record in records]
        before = [path.read_bytes() for path in paths]
        watchers = [module.NoticeWatcher(SimpleNamespace(jobs=self.jobs, parent_session_id=sid, interval=0.05,
            sealed_batch_id="", queue_socket=self.root / "private.sock"), {f"att-long-run-{number}"}, None)
            for number in range(4)]
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once") as queued, \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed") as history:
            for watcher in watchers:
                watcher.start()
            try:
                time.sleep(0.5)
                self.assertEqual([path.read_bytes() for path in paths], before)
                with self.courier("codex", sid, receive=True) as sent:
                    _notice_fixture().peer_steward._reconcile_obligations(self.store, self.duties(sid))
            finally:
                for watcher in watchers:
                    watcher.close()
        queued.assert_not_called()
        history.assert_not_called()
        told = "\n".join(message["text"] for message in sent)
        self.assertEqual([record["delivery_id"] in told for record in records], [True] * 3)
        self.assertEqual([watcher.error_count_total for watcher in watchers], [0] * 4)

    def test_a_notice_the_windows_queue_took_closes_by_its_conversation_and_holds_back_no_other(self):
        # 12-30: a window had read 28 notices its watchers put into its queue, none was closed, and once only the
        # runner sent notices, the window's next ones waited behind them for good.
        import dispatch_recipient_receipt as receipts
        sid = "queued-window"
        read, unseen, fresh = (self.ordinary(sid, label=label)[1] for label in ("read", "unseen", "fresh"))
        module = load_completion_module()
        pending, texts = module.pending_delivery, {}
        for record in (read, unseen):
            owner, delivery = "codex-notice:gone", record["delivery_id"]
            claimed = pending.claim(self.root, sid, delivery, claim_owner=owner, lease_seconds=0.05,
                                    require_generation_proof=False, jobs=self.jobs)
            identity = pending.submission_fence_identity(claimed, sid)
            pending.prepare_submission_fence(self.root, sid, delivery, claim_owner=owner, expected_identity=identity)
            pending.record_submission_accepted(self.root, sid, delivery, claim_owner=owner,
                                               expected_identity=identity, queue_submission_id="item-" + delivery[-6:])
        texts[read["delivery_id"]] = ["the notice's own words\n" + receipts.receipt_marker(read, sid)]
        texts[unseen["delivery_id"]] = ["another notice's words\n" + receipts.receipt_marker(read, sid)]
        time.sleep(0.1)                                            # past both leases
        def state(record):
            return pending.read(self.root, sid, record["delivery_id"])["state"]
        told = []
        import codex_queue_delivery
        with mock.patch.object(codex_queue_delivery, "received_texts",
                               side_effect=lambda _socket, _sid, delivery, labelled: texts[delivery]):
            for _round in range(2):
                with self.courier("codex", sid, receive=True) as sent:
                    _notice_fixture().peer_steward._reconcile_obligations(self.store, self.duties(sid))
                told += [message["text"] for message in sent]
            self.assertEqual((state(read), state(unseen), state(fresh)), ("acked", "claimed", "acked"))
            self.assertEqual([[record["delivery_id"] in text for record in (read, unseen, fresh)] for text in told],
                             [[False, False, True]])               # one message, with the new notice alone
            texts[unseen["delivery_id"]] = ["the notice's own words\n" + receipts.receipt_marker(unseen, sid)]
            _notice_fixture().peer_steward._reconcile_obligations(self.store, self.duties(sid))
        self.assertEqual(state(unseen), "acked")                   # seen there later, closed then

    def test_a_queued_stop_gets_its_receipt_at_the_pass_after_it_is_read(self):
        module, watcher, path, sid, _target, _meta = self.notice()
        pending, adds = module.pending_delivery, []
        def queued(*_args, **kwargs):
            if kwargs["allow_add"]:
                kwargs["before_add"]()
                adds.append(1)
            return {"status": "queued", "queued_submission_id": "item", "already_pending": not kwargs["allow_add"]}
        self.look(module, watcher, send=queued)
        self.assertEqual((pending.read(self.root, sid, path.stem)["state"], len(adds)), ("sent-ambiguous", 1))
        time.sleep(0.15)                                           # past the clock tick of those writes
        self.look(module, watcher, send=queued)
        opened, read_text = [], Path.read_text
        def counted(this, *args, **kwargs):
            opened.extend([this] if this == path else [])
            return read_text(this, *args, **kwargs)
        with mock.patch.object(Path, "read_text", counted):
            for _pass in range(3):
                self.look(module, watcher, send=queued)
        self.assertEqual((opened, len(adds)), ([], 1))             # asked every pass, its file left alone
        self.look(module, watcher, consumed={"id": "turn"}, send=queued)
        self.assertEqual((pending.read(self.root, sid, path.stem)["state"], len(adds)), ("acked", 1))

    def test_only_a_changed_file_is_read_again_and_a_sibling_wakes_nobody(self):
        module, one, _path, sid, _target, _meta = self.notice()
        _module, two, _path, _sid, _target, other = self.notice()
        idle = module.NoticeWatcher(one.args, {"att-still-running"}, None)
        with mock.patch.object(module.NoticeWatcher, "_open_notice", autospec=True,
                               side_effect=module.NoticeWatcher._open_notice) as read, \
             mock.patch.object(idle, "_one", wraps=idle._one) as taken:
            time.sleep(0.15)                                   # past the clock tick of the fixture's writes
            self.look(module, idle)
            self.assertEqual(read.call_count, 2)
            for _pass in range(5):
                self.look(module, idle)
            self.assertEqual(read.call_count, 2)               # nothing changed, nothing read
            self.assertEqual(len(self.look(module, two)), 1)   # the sibling claims, sends and acks its own
            read.reset_mock()
            time.sleep(0.15)
            for _pass in range(5):
                self.look(module, idle)
            self.assertEqual(read.call_count, 1)               # that one file, once
            taken.assert_not_called()
        self.assertEqual({owner for owner in (idle.error_count_total, two.error_count_total)}, {0})

    def test_one_unreadable_record_does_not_hide_the_others(self):
        module, watcher, path, sid, _target, _meta = self.notice()
        for name, content in (("delivery-" + "0" * 64, "not json"), ("delivery-" + "1" * 64, "[]"),
                              ("delivery-" + "2" * 64, '{"receipt": {"kind": "supervision"}}')):
            path.with_name(name + ".json").write_text(content)
        path.with_name("delivery-" + "3" * 64 + ".json").symlink_to(path.with_name("missing"))
        self.assertEqual(watcher._candidate_paths(), [(path, sid)])

    def test_a_stop_raised_while_waiting_is_sent_within_one_look(self):
        module, watcher, first, sid, _target, meta = self.notice()
        import dispatch_supervision
        first.unlink()
        watcher.args.interval = 0.05
        sent = []
        def add(*_args, **kwargs):
            kwargs["before_add"]()
            sent.append(time.monotonic())
            return {"status": "consumed", "turn_id": "exact-turn"}
        with mock.patch.object(module.codex_queue_delivery, "send_at_least_once", side_effect=add), \
             mock.patch.object(module.codex_queue_delivery, "_known_consumed", return_value=None):
            watcher.start()
            try:
                time.sleep(0.4)                                # its first full look is long over
                record, = dispatch_supervision.materialize(self.jobs, {meta["attempt_id"]}, reason="join-deadline")
                raised, limit = time.monotonic(), time.monotonic() + 20
                while not sent and time.monotonic() < limit:
                    time.sleep(0.01)
            finally:
                watcher.close()
        self.assertEqual(len(sent), 1, list(watcher.errors))
        self.assertLess(sent[0] - raised, 5.0)                 # far inside the thirty-second full look
        self.assertEqual(module.pending_delivery.read(self.root, sid, record["delivery_id"])["state"], "acked")

    def test_a_stop_that_cannot_be_sent_is_not_judged_again_until_the_queue_answers(self):
        module, watcher, path, sid, _target, _meta = self.notice()
        gone, answers = module.codex_queue_delivery.QueueDeliveryError("queue-endpoint-unavailable"), False
        with mock.patch.object(module, "_control_socket_connection_failed", side_effect=lambda _path: not answers), \
             mock.patch.object(module.notice_receipt, "validate_pending_record",
                               side_effect=module.notice_receipt.validate_pending_record) as judged:
            self.look(module, watcher, send=gone)
            tried = judged.call_count
            for _pass in range(5):
                self.look(module, watcher, send=gone)
            self.assertEqual(judged.call_count, tried)
            answers = True
            time.sleep(0.1)                                    # the first retry delay of the record
            self.assertEqual(len(self.look(module, watcher)), 1)
        self.assertEqual(module.pending_delivery.read(self.root, sid, path.stem)["state"], "acked")

    def test_a_deferred_claim_is_not_judged_again_before_its_time(self):
        module, watcher, _path, _sid, _target, _meta = self.notice()
        deferred = module.pending_delivery.PendingDeliveryError(
            "pending-delivery-retry-deferred", "remaining_ns=5000000000")
        with mock.patch.object(module.pending_delivery, "claim", side_effect=deferred) as claim, \
             mock.patch.object(module.time, "monotonic", side_effect=lambda: now) as _clock:
            now = 1000.0
            for now, tries in ((1000.0, 1), (1002.0, 1), (1004.9, 1), (1005.1, 2)):
                self.look(module, watcher)
                self.assertEqual(claim.call_count, tries, now)


class QuietRoundTest(unittest.TestCase):
    """A batch that only runs costs one whole round a minute, and any change ends that rest at the next look."""

    ATTEMPT = "att-quiet-round"

    def setUp(self):
        import dispatch_contract
        import peer_obligations
        from workflow_state import WorkflowLedger
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs.log"
        self.module = load_completion_module()
        self.child = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(lambda: (self.child.kill(), self.child.wait()))
        self.start = dispatch_contract.process_start_ticks(self.child.pid)
        self.namespace = dispatch_contract.process_namespace_identity()
        self.write("open")
        self.journal = WorkflowLedger("rt-quiet", "0" * 64, jobs=self.jobs).journal_path
        self.release = None
        patcher = mock.patch.object(peer_obligations, "release_successor_binding", side_effect=lambda: self.release)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.args = SimpleNamespace(jobs=self.jobs, interval=2.0, timeout=86400.0, _resume_execution=True,
                                    parent_lifetime=None)
        self.now, self.looks, self.joins, self.pieces, self.change = 0.0, 0, [], [], None

    def write(self, status):
        self.jobs.write_text(f"2026-12-30T00:00:00Z\t{status}\t/r\t/w\tquiet\t"
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,execution_surface=registered-headless,"
            "registered_worker=1,launch_claimed=1,launch_started=1,worker_type=owner,harness=codex,"
            f"parent_completion_delivery=codex-native-queue,attempt_id={self.ATTEMPT},parent_sid={SESSION},"
            f"route_id=rt-quiet,route_hash={'0' * 64},route_node=execute,pid={self.child.pid},"
            f"pid_start={self.start},pgid={self.child.pid},pid_observer_ns={self.namespace}\n")

    def checkpoint(self):
        """One checkpoint on a clock of its own; ``self.change`` happens during its third look."""
        def sleep(seconds):
            self.now += seconds
            self.looks += 1
            if self.looks == 3 and self.change:
                self.change()
        def join(args, attempts):
            self.joins.append(self.now)
            self.pieces.append(args.timeout)
            return {"state": "timeout"}
        with mock.patch.object(self.module.time, "sleep", side_effect=sleep), \
             mock.patch.object(self.module.time, "monotonic", side_effect=lambda: self.now), \
             mock.patch.object(self.module, "run_join", side_effect=join):
            return self.module._join_checkpoint(self.args, {self.ATTEMPT})

    def test_a_running_batch_costs_one_round_a_minute(self):
        for _round in range(6):
            self.checkpoint()
        self.assertEqual(self.joins, [0.0, 60.0, 120.0, 180.0, 240.0, 300.0])
        self.assertEqual(set(self.pieces), {0.0})                 # each a single look of the join
        self.write("done")
        self.checkpoint()
        self.assertEqual(self.pieces[-1], self.module.JOIN_CHECKPOINT_SECONDS)  # settling is followed as before

    def test_the_rest_never_outlasts_the_watch_deadline(self):
        self.args._watch_deadline = 75.0
        for _round in range(3):
            self.checkpoint()
        self.assertEqual(self.joins, [0.0, 60.0, 76.0])

    def test_every_change_ends_the_rest_at_the_next_look(self):
        def stop():
            self.child.kill()
            self.child.wait()
        def journal():
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            self.journal.write_text("{}\n")
        for name, change in (("gate or close in the route's journal", journal),
                             ("row closed", lambda: self.write("done")), ("process ended", stop)):
            with self.subTest(change=name):
                self.write("open")
                self.args._quiet_round, self.looks, self.change = None, 0, None
                self.checkpoint()
                self.change, before = change, self.now
                self.checkpoint()
                self.assertEqual((self.looks, self.joins[-1] - before), (3, 6.0))

    def test_a_newer_release_or_a_lost_lease_ends_the_rest_as_before(self):
        self.checkpoint()
        self.change = lambda: setattr(self, "release", "/data/current")
        with self.assertRaises(self.module.ObserverReleaseMoved):
            self.checkpoint()
        self.assertEqual((self.looks, len(self.joins)), (3, 1))   # the older code joins nothing any more
        self.release, self.looks, self.args._quiet_round = None, 0, None
        lost = []
        with mock.patch.object(self.module, "_observer_ownership_lost", side_effect=lambda _args: bool(lost)):
            self.checkpoint()
            self.change = lambda: lost.append(1)
            self.checkpoint()
        self.assertEqual(self.looks, 3)

    def test_a_parent_window_that_ends_and_a_failed_round_do_not_wait_a_minute(self):
        window = subprocess.Popen(["sleep", "300"])
        self.addCleanup(lambda: (window.kill(), window.wait()))
        self.args.parent_lifetime = {"pid": window.pid, "pid_start": "1"}
        self.checkpoint()
        self.change = lambda: (window.kill(), window.wait())
        self.checkpoint()
        self.assertEqual(self.looks, 3)
        self.change, self.looks = None, 0
        self.module._observer_error_round(self.args, ValueError("fixture"))
        self.checkpoint()
        self.assertEqual(self.looks, 0)

    def test_the_end_of_the_work_is_known_within_one_interval(self):
        self.args.interval = 0.05
        ended = []
        def join(_args, _attempts):
            return {"state": "ready" if self.child.poll() is not None else "timeout"}
        def finish():
            time.sleep(0.5)
            self.child.kill()
            self.child.wait()
            ended.append(time.monotonic())
        worker = threading.Thread(target=finish)
        with mock.patch.object(self.module, "run_join", side_effect=join) as joined:
            worker.start()
            while self.module._join_checkpoint(self.args, {self.ATTEMPT})["state"] != "ready":
                pass
            known = time.monotonic()
        worker.join()
        self.assertLess(known - ended[0], 2.0)
        self.assertLessEqual(joined.call_count, 3)


if __name__ == "__main__":
    unittest.main()
