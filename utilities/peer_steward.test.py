#!/usr/bin/env python3
"""Unit tests for utilities/peer-steward.py (SD-122 (9) steward wait/start)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import concurrent.futures
import contextlib
import copy
import errno
import fcntl
import hashlib
import io
import importlib.util
import json
import math
import multiprocessing
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from split_module_fixture import patch_split, split_patch  # noqa: E402

_HERE = Path(__file__).resolve().parent
# Real capture fixtures: codex-cli 0.162.1 via tmux capture-pane, 80x40 and
# 40x30, alt-screen and inline launches; README records each file's provenance.
_CODEX_REVIEW_FIXTURES = _HERE / "fixtures" / "codex-0.162.1-hook-review"


def _queue_error(*args, **kwargs):
    from codex_queue_delivery import QueueDeliveryError
    return QueueDeliveryError(*args, **kwargs)


def _codex_snapshot(name):
    text = (_CODEX_REVIEW_FIXTURES / name).read_text()
    separators = [index for index, row in enumerate(text.splitlines()) if row == "---"]
    return "\n".join(text.splitlines()[separators[1] + 1:]) if len(separators) >= 2 else text


def _codex_capture(name):
    text = (_CODEX_REVIEW_FIXTURES / name).read_text()
    body, delimiter, _tail = text.rpartition("# capture fixture delimiter\n")
    if not delimiter:
        raise AssertionError(f"capture fixture delimiter missing: {name}")
    return body


_SPEC = importlib.util.spec_from_file_location("peer_steward", str(_HERE / "peer-steward.py"))
peer_steward = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(peer_steward)
sys.path.insert(0, str(_HERE.parent / "tools"))
sys.path.insert(0, str(_HERE))
import fixture_processes  # noqa: E402
import claude_process_identity  # noqa: E402
terminal_surface = peer_steward.terminal_surface
import peer_address  # noqa: E402
import peer_session_fixture  # noqa: E402
# The production procfs reader, kept for fixtures that run a real native process;
# `install` swaps in the older simulated-inventory bridge for everything else.
_REAL_NATIVE_SESSIONS = peer_address.native_sessions
peer_session_fixture.install(peer_steward)


def _register_completion_fixture(jobs, attempt, metadata):
    """Materialize a private registered completion through the ordinary row API."""
    import dispatch_contract as contract
    import dispatch_completion_join as join

    route = jobs.with_name(attempt + "-route.json")
    metadata = dict(attempt_schema_version="2", dispatch_depth="1", transport="headless",
        execution_surface="registered-headless", registered_worker="1",
        fallback_hop="same-harness-headless", worker_type="owner", harness="codex",
        attempt_id=attempt, route_hash="sha256:" + "a" * 64, route_file=str(route), **metadata)
    route.write_text(json.dumps({key: metadata[key] for key in ("route_id", "route_hash")}))
    pipe = ",".join(key + "=" + value for key, value in metadata.items())
    if not contract.claim_attempt_row(jobs, attempt, f"now\tdone\t{jobs.parent}\t-\tfixture\t{pipe}"):
        raise AssertionError("private completion fixture was not registered")
    return join.current_attempt_row(jobs, attempt)


class _TmpRootMixin:
    def setUp(self):
        # Whether the calling session descends from a service (Claude's background daemon, a
        # Codex app-server) is a value the test sets, not what this machine's process tree says:
        # the same test gives the same result run from a plain shell or under such a service.
        pin = mock.patch.object(peer_address, "_service_hosted", return_value=False)
        pin.start()
        self.addCleanup(pin.stop)
        self._tmp = fixture_processes.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_root = Path(self._tmp.name)
        self.jobs_path = self.tmp_root / "jobs.log"
        self.jobs_path.touch()
        self._old_environ = dict(os.environ)
        for key in tuple(os.environ):
            if key.startswith(("AGENT_", "HERDR_", "OPENCODE_", "CLAUDE_", "CODEX_", "XDG_")):
                os.environ.pop(key, None)
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs_path)
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.tmp_root)
        artifacts = self.tmp_root / "artifacts"
        cycle_dir = artifacts / "cycle"
        output_dir = cycle_dir / "artifacts"
        runtime_dir = self.tmp_root / "runtime"
        for path in (output_dir, runtime_dir):
            path.mkdir(parents=True, exist_ok=True)
        os.environ["AGENT_ARTIFACT_ROOT"] = str(artifacts)
        os.environ["AGENT_ARTIFACT_CYCLE_DIR"] = str(cycle_dir)
        os.environ["AGENT_ARTIFACT_OUTPUT_DIR"] = str(output_dir)
        os.environ["AGENT_ARTIFACT_CAMPAIGN_ID"] = "campaign-fixture"
        os.environ["AGENT_ARTIFACT_CYCLE_ID"] = "cycle-fixture"
        os.environ["AGENT_ARTIFACT_PRODUCER_ID"] = "producer-fixture"
        os.environ["AGENT_RUNTIME_DIR"] = str(runtime_dir)
        fixture_store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        self.assertTrue(fixture_store.ensure_directory(),
                        "fixture starts with an existing obligations root")
        # `steward_marker_roots()`'s fleet-reader branch also adds
        # `stable_state_root(os.environ)` and every installed runtime's own root
        # (~/.codex, ~/.claude, ~/.config/opencode) as read candidates; without
        # isolating HOME too those fall through to this machine's real roots.
        os.environ["HOME"] = str(self.tmp_root / "home")
        # A worker runtime's XDG_CONFIG_HOME points at runtime-owned config
        # without the test's scoped files; pin it to the isolated HOME so
        # config-home lookups stay inside the fixture.
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp_root / "home" / ".config")
        os.environ["XDG_DATA_HOME"] = str(self.tmp_root / "home" / ".local" / "share")
        os.environ["XDG_CACHE_HOME"] = str(self.tmp_root / "home" / ".cache")
        os.environ["XDG_STATE_HOME"] = str(self.tmp_root / "home" / ".local" / "state")
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ.pop("CODEX_HOME", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.pop("AGENT_HOME", None)
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("CODEX_THREAD_ID", None)
        os.environ.pop("AGENT_SESSION_ID", None)
        os.environ.pop("AGENT_HERDR_SESSION", None)
        self._old_herdr_session = peer_steward._HERDR_SESSION
        peer_steward._HERDR_SESSION = None
        self._original_ensure_normal_runner = peer_steward.peer_obligations.ensure_normal_runner
        runner_patch = mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner", return_value=False)
        runner_patch.start()
        self.addCleanup(runner_patch.stop)
        # Existing peer tests use already admitted fixture panes. The shared
        # admission is tested against real ptys in pane_ownership.test.py.
        import pane_ownership
        proof = mock.patch.object(pane_ownership, "verified_pane", side_effect=lambda pane, *a, **kw: pane or "")
        proof.start()
        self.addCleanup(proof.stop)
        self.addCleanup(lambda: setattr(peer_steward, "_HERDR_SESSION", self._old_herdr_session))
        census_patch = mock.patch.object(
            claude_process_identity, "claude_session_census",
            return_value=(False, set(), {"fixture-census-incomplete"}),
        )
        census_patch.start()
        self.addCleanup(census_patch.stop)
        self.addCleanup(self._restore_environ)

    def _restore_environ(self):
        os.environ.clear()
        os.environ.update(self._old_environ)

    def _all_records(self):
        root = peer_steward.peer_message.peer_state_root() / "peer-messages"
        if not root.is_dir():
            return []
        recs = []
        for month in root.glob("*"):
            for f in month.glob("*.jsonl"):
                for line in f.read_text().splitlines():
                    if line.strip():
                        recs.append(json.loads(line))
        return recs


def _herdr_json(payload):
    """Measured herdr 0.8.0 shape: success -> stdout + exit 0; an `error` payload
    -> STDERR + exit 1.  The fixture must reproduce the split, or a stdout-only
    reader passes every test and still misclassifies every real timeout."""
    if isinstance(payload, dict) and "error" in payload:
        return subprocess.CompletedProcess(["herdr"], 1, stdout="", stderr=json.dumps(payload))
    return subprocess.CompletedProcess(["herdr"], 0, stdout=json.dumps(payload), stderr="")


def _stop_fixture_claude(proc):
    proc.kill()
    proc.wait(timeout=5)


def _spawn_fixture_claude(test, seconds, env):
    argv = ["/usr/bin/claude", str(seconds)]
    proc = subprocess.Popen(argv, executable="/bin/sleep", env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    test.addCleanup(_stop_fixture_claude, proc)
    # Keep the fake runtime's executable. Wait for its exact argv and environment
    # to be visible, since sleep has no startup output of its own.
    expected = b"\0".join(os.fsencode(word) for word in argv) + b"\0"
    directory = Path("/proc") / str(proc.pid)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and proc.poll() is None:
        if (directory / "cmdline").read_bytes() == expected and (directory / "environ").read_bytes():
            return proc
        time.sleep(0.01)
    test.fail("fixture Claude did not publish its argv and environment")


class _NativeSeat:
    """A real native session the production readers can see, with no Herdr.

    One process whose argv[0] is ``claude`` plus the runtime's own registry record
    (``~/.claude/sessions/<pid>.json``): exactly what ``peer_address.native_sessions``
    and ``terminal_surface.native_turn`` read. ``set`` rewrites the record's status the
    way the runtime does; ``end`` stops the process, which is what a confirmed end is.
    """

    STATUS = {"idle": "idle", "working": "busy", "blocked": "waiting"}
    cwd = None  # a test that needs Fleet's registry row for this session gives the record its directory

    def __init__(self, test, *, sid, pane="w1:p9", status="idle", name=None, server=None):
        import pane_ownership
        self.sid, self.pane, self.name = sid, pane, name
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_", "HERDR_", "TMUX"))}
        env["HERDR_PANE_ID"] = pane
        if server:
            env["HERDR_SESSION"] = server
        self.proc = _spawn_fixture_claude(test, 3600, env)
        self.pid = self.proc.pid
        self.birth = str(pane_ownership._process(self.pid)[5])
        self.path = Path(os.environ["HOME"]) / ".claude" / "sessions" / f"{self.pid}.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.set(status)

    def set(self, status):
        record = {"sessionId": self.sid, "procStart": self.birth,
                  "status": self.STATUS.get(status, status), **({"cwd": self.cwd} if self.cwd else {})}
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(record), encoding="utf-8")
        os.replace(temporary, self.path)

    def rebind(self, sid):
        """The runtime now names another session for this same process (e.g. /clear)."""
        self.sid = sid
        self.set("idle")

    def end(self):
        _stop_fixture_claude(self.proc)


def _idle_shell_run(argv, **kwargs):
    if argv[:3] == ["herdr", "pane", "process-info"]:
        return _herdr_json({"result": {"process_info": {
            "pane_id": "w1:pM", "shell_pid": 101, "foreground_process_group_id": 101,
            "foreground_processes": [{"pid": 101, "argv": ["zsh"]}],
        }}})
    return _herdr_json({"result": {"pane": {}}})


class CompletionConsumerCorrectionTest(_TmpRootMixin, unittest.TestCase):
    def test_message_uses_saved_server_for_resolution_and_transport_and_restores_on_error(self):
        import peer_address
        import session_shell
        store = peer_steward.peer_obligations.ObligationStore()
        ident = {"server": "secondary", "pane": "w1:p9", "harness": "claude",
                 "session_id": "sid-peer"}
        duty = store.create("message-server", "message", ident,
                            {"target": "peer", "ref": "r" * 32})
        row = {"state": "pending", "to": {"harness": None, "session_id": None, "name": "peer"},
               "created": time.time()}
        recipient = {"harness": "claude", "session_id": "sid-peer"}
        calls = []

        def resolve(target, *, server=None, **_kw):
            calls.append(("resolve", target, server, peer_steward._HERDR_SESSION))
            return {"harness": "claude", "session_id": "sid-peer"}, None

        def bind(ref, bound):
            calls.append(("bind", bound))
            return dict(row, bound_to=dict(bound))

        def deliver(ref, harness, sid):
            calls.append(("deliver", harness, sid, peer_steward._HERDR_SESSION))
            return {"reason": "recipient-busy"}

        peer_steward._HERDR_SESSION = "caller"
        with mock.patch.object(peer_steward.peer_message, "_read_pending", side_effect=lambda ref: row), \
             mock.patch.object(peer_address, "resolve", side_effect=resolve), \
             mock.patch.object(peer_steward.peer_message, "bind_unresolved_pending_recipient",
                               side_effect=bind), \
             mock.patch.object(peer_steward.peer_message, "pending_delivery_recipient",
                               return_value=recipient), \
             mock.patch.object(session_shell, "exact_binding",
                               return_value=({"harness": "claude", "sid": "sid-peer"}, None)), \
             mock.patch.object(session_shell, "deliver_pending", side_effect=deliver):
            peer_steward._resume_message_obligation(duty, store)
            self.assertEqual(calls, [("resolve", "peer", "secondary", "secondary"),
                                     ("bind", recipient),
                                     ("deliver", "claude", "sid-peer", "secondary")])
            self.assertEqual(store.get(duty["id"])["state"], "pending")
            self.assertEqual(store.get(duty["id"])["observation"]["reason"], "recipient-busy")
            self.assertEqual(row["state"], "pending")
            self.assertEqual(peer_steward._HERDR_SESSION, "caller")
            with mock.patch.object(session_shell, "deliver_pending", side_effect=RuntimeError("probe")):
                with self.assertRaises(RuntimeError):
                    peer_steward._resume_message_obligation(duty, store)
            self.assertEqual(peer_steward._HERDR_SESSION, "caller")

    def test_herdr_sidless_readiness_accepts_only_the_session_its_process_proves(self):
        observed = ("idle", {"harness": "codex", "session_id": "-", "pane": "w1:pX"})
        info = {"shell_pid": 123, "foreground_processes": [{"pid": 456}]}
        obligations = peer_steward.peer_obligations
        for expected, verified, session in ((None, True, "proven-thread"),
                                            ("proven-thread", True, "proven-thread"),
                                            ("other-thread", False, "-")):
            with self.subTest(expected=expected), \
                 mock.patch.object(peer_steward, "_proven_session", return_value="proven-thread"), \
                 patch_split(peer_steward, "_proc_start_ticks", return_value="birth"), \
                 mock.patch.object(obligations, "execution_attempts_for_processes", return_value=()), \
                 mock.patch.object(obligations, "bound_work_for_pane", return_value=((), "observed")), \
                 mock.patch.object(obligations, "pane_readiness", side_effect=lambda **kw: kw):
                readiness = peer_steward._pane_readiness(
                    "w1:pX", "idle", expected_harness="codex", expected_sid=expected,
                    purpose="input", target_observation=observed, pane_info=info)
            self.assertEqual(dict(readiness["provenance"])["observed_state"], "idle")
            self.assertEqual((readiness["identity_verified"], readiness["session_id"]),
                             (verified, session))

    def test_readiness_forwards_the_runner_pass_context_to_bound_work(self):
        from peer_read_context import PeerReadContext

        context = PeerReadContext(registry_append_only=True)
        identity = {"harness": "codex", "session_id": "sid-peer", "pane": "w1:p9"}
        info = {"shell_pid": 101, "foreground_processes": []}
        with mock.patch.object(peer_steward, "_retire_pane_info", return_value=info), \
             patch_split(peer_steward, "_proc_start_ticks", return_value="22"), \
             mock.patch.object(peer_steward.peer_obligations, "execution_attempts_for_processes",
                               return_value=()), \
             mock.patch.object(peer_steward.peer_obligations, "bound_work_for_pane",
                               return_value=((), "observed")) as bound, \
             mock.patch.object(peer_steward.peer_obligations, "pane_readiness",
                               return_value=SimpleNamespace(state="ready", reason="")):
            peer_steward._pane_readiness(
                "peer", "idle", target_observation=("idle", identity), pane_info=info,
                read_context=context)
        bound.assert_called_once()
        self.assertIs(bound.call_args.kwargs["read_context"], context)
        self.assertTrue(bound.call_args.kwargs["registry_append_only"])

    def test_delay_notice_is_minted_once_across_replaced_checkpoints(self):
        store = peer_steward.peer_obligations.ObligationStore()
        sender = {"harness": "codex", "session_id": "sid-sender", "name": None}
        duty = store.create("delay-" + "o" * 32, "message", {"server": "default"},
                            {"delay_notice_for": "o" * 32, "target": "sid-sender",
                             "body": "[notice] still pending", "from": {"harness": "claude"},
                             "to": sender})
        minted = []

        def prepare(*a, **kw):
            minted.append("n%031d" % len(minted))
            return "text", minted[-1]

        row = {"state": "pending", "to": sender, "created": time.time()}
        with mock.patch.object(peer_steward.peer_message, "prepare_peer_message", side_effect=prepare), \
             mock.patch.object(peer_steward.peer_message, "_read_pending", side_effect=lambda ref: row), \
             mock.patch.object(peer_steward.peer_message, "deliver_pending_codex",
                               side_effect=lambda *_a, **_kw: row.update(state="queued")) as transport, \
             mock.patch.object(peer_steward, "_retire_target",
                               return_value=("idle", {"pane": "-"}, 0, None)):
            for _ in range(3):
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
        self.assertEqual(len(minted), 1)
        observation = store.get(duty["id"])["observation"]
        self.assertEqual((observation["ref"], observation["reason"]),
                         (minted[0], "awaiting-native-receiver"))
        transport.assert_called_once()

class WaitTest(_TmpRootMixin, unittest.TestCase):
    """`wait` resolves and waits on Hearting's native session records; Herdr is never asked."""

    def _wait(self, target="claude:sid-123", until=None, timeout=None, ref=None):
        argv = ["wait", target]
        for u in until or []:
            argv += ["--until", u]
        if timeout is not None:
            argv += ["--timeout", str(timeout)]
        for r in ref or []:
            argv += ["--ref", r]
        return peer_steward.main(argv)

    @staticmethod
    def _agent(status="idle", sid="sid-123", harness="claude", name="fleet-cycle2"):
        return {"result": {"agent": {
            "agent": harness, "agent_session": {"value": sid}, "agent_status": status,
            "name": name, "pane_id": "w1:pM"}, "type": "agent_info"}}

    @contextlib.contextmanager
    def native(self, *, identity="found", wait=None):
        """The native resolver and terminal read stand in; any Herdr call fails the test."""
        resolved = ({"harness": "claude", "session_id": "sid-123", "pane": "w1:pM"}, None) \
            if identity == "found" else (None, "target-name-not-found")
        if isinstance(wait, BaseException):
            wait_args = {"side_effect": wait}
        else:
            wait_args = {"return_value": wait}
        with mock.patch.object(peer_address, "resolve", return_value=resolved), \
             mock.patch.object(peer_steward.terminal_surface, "wait_native", **wait_args) as native_wait, \
             mock.patch.object(peer_steward, "_run_herdr_wait", side_effect=AssertionError("Herdr wait")), \
             mock.patch.object(peer_steward, "_resolve_target", side_effect=AssertionError("Herdr get")), \
             mock.patch.object(peer_steward, "_herdr_missing", side_effect=AssertionError("Herdr probe")), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=AssertionError("subprocess")):
            self.native_wait = native_wait
            yield native_wait

    def test_idle_target_returns_zero_with_five_typed_fields(self):
        with self.native(wait=self._agent("idle")) as native_wait, \
                mock.patch("builtins.print") as print_mock:
            rc = self._wait()
        self.assertEqual(rc, 0)
        # One bounded native wait, no poll loop here; the loop (if any) is inside it.
        native_wait.assert_called_once()
        line = print_mock.call_args[0][0]
        self.assertEqual(line, "state=idle agent=claude session_id=sid-123 name=fleet-cycle2 pane=w1:pM")

    def test_unrecognized_agent_status_is_normalized_to_unknown(self):
        with self.native(wait=self._agent("busy")), mock.patch("builtins.print") as print_mock:
            rc = self._wait()
        self.assertEqual(rc, 0)
        self.assertIn("state=unknown", print_mock.call_args[0][0])
        self.assertEqual(peer_steward.peer_message.read_steward_markers(), {})

    def test_timeout_exit_3(self):
        with self.native(wait={"error": {"code": "timeout"}}), mock.patch("builtins.print"):
            self.assertEqual(self._wait(), 3)

    def test_confirmed_session_end_is_exit_2_and_never_a_done_state(self):
        # `wait_native` carries a confirmed-ended agent beside its error, not under `result`.
        ended = {"error": {"code": "session_ended"}, "agent": self._agent("working")["result"]["agent"]}
        with self.native(wait=ended), mock.patch("builtins.print") as print_mock:
            self.assertEqual(self._wait(), 2)
        self.assertIn("state=session-ended", print_mock.call_args[0][0])

    def test_wait_on_a_mistyped_target_records_but_never_marks(self):
        """Review round 1 #2: marking before the target answered made one typo a
        permanent bold-yellow badge over an empty steward strip."""
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-innocent"
        with self.native(identity="missing"), mock.patch("builtins.print"):
            self.assertEqual(self._wait(target="no-such-target"), 4)
        self.assertEqual(len(self._all_records()), 1)
        self.assertEqual(peer_steward.peer_message.read_steward_markers(), {})
        self.assertFalse(peer_steward.peer_message.steward_marker_path("claude", "sid-innocent").exists())

    def test_wait_marks_the_caller_only_after_a_real_target_answered(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        with self.native(wait=self._agent("idle", harness="claude")), mock.patch("builtins.print"):
            self.assertEqual(self._wait(), 0)
        markers = peer_steward.peer_message.read_steward_markers()
        self.assertEqual(set(markers), {("claude", "sid-steward")})
        entry = markers[("claude", "sid-steward")]["targets"]["sid-123"]
        self.assertEqual((entry["harness"], entry["session_id"], entry["kind"], entry["source"]),
                         ("claude", "sid-123", "watch", "watch"))
        # a timeout names no answered state, so it marks nothing
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward-2"
        with self.native(wait={"error": {"code": "timeout"}}), mock.patch("builtins.print"):
            self.assertEqual(self._wait(), 3)
        self.assertNotIn(("claude", "sid-steward-2"), peer_steward.peer_message.read_steward_markers())
        # an unresolved target: record, no flag
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward-3"
        with self.native(identity="missing"), mock.patch("builtins.print"):
            self.assertEqual(self._wait(), 4)
        self.assertNotIn(("claude", "sid-steward-3"), peer_steward.peer_message.read_steward_markers())

    def test_wait_marker_uses_the_native_name_and_pane_keyed_by_the_session(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        with self.native(wait=self._agent("idle", sid="sid-new", name="hearting-1d")), \
                mock.patch("builtins.print"):
            self.assertEqual(self._wait(), 0)
        entries = peer_steward.peer_message.read_steward_markers()[("claude", "sid-steward")]["targets"]
        self.assertEqual(set(entries), {"sid-123"})
        self.assertEqual((entries["sid-123"]["name"], entries["sid-123"]["pane"]),
                         ("hearting-1d", "w1:pM"))

    def test_an_unreadable_native_wait_is_unavailable_exit_4_never_an_end(self):
        for wait in (None, RuntimeError("unreadable"), {"error": {"code": "unknown"}}):
            with self.subTest(wait=repr(wait)), self.native(wait=wait), \
                    mock.patch("builtins.print") as print_mock:
                self.assertEqual(self._wait(), 4)
            self.assertIn("state=unknown", print_mock.call_args_list[0][0][0])
            self.assertNotIn("session-ended", print_mock.call_args_list[0][0][0])

    def test_wait_asks_native_once_with_the_resolved_identity_and_bounds(self):
        with self.native(wait={"error": {"code": "timeout"}}) as native_wait, mock.patch("builtins.print"):
            self._wait(until=["idle"], timeout=250)
        native_wait.assert_called_once_with("claude", "sid-123", ["idle"], 250,
                                            pane="w1:pM", server="default")

    def test_one_watch_record_written_at_wait_start_body_empty(self):
        with self.native(wait={"error": {"code": "timeout"}}), mock.patch("builtins.print"):
            self._wait(target="claude:sid-123", ref=["rt-abc"])
        recs = self._all_records()
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["kind"], "watch")
        self.assertEqual(rec["to"]["session_id"], "sid-123")
        self.assertEqual(rec["body_sha256"], hashlib.sha256(b"").hexdigest())
        self.assertEqual(rec["refs"], ["rt-abc"])

    def test_watch_record_written_even_when_the_target_does_not_resolve(self):
        with self.native(identity="missing"), mock.patch("builtins.print"):
            self._wait(target="peer-b")
        recs = self._all_records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["kind"], "watch")

    def test_unresolved_target_names_a_fallback(self):
        with self.native(identity="missing"), mock.patch("builtins.print") as print_mock:
            self._wait()
        line = print_mock.call_args[0][0]
        # #1576 review follow-up: a native-record failure is not named after Herdr.
        self.assertTrue(line.startswith("native-unavailable "), line)
        self.assertNotIn("herdr-unavailable", line)
        self.assertIn("fallback=", line)

    def test_claude_session_env_selects_claude_native_notify_idle_fallback(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-claude"
        with self.native(identity="missing"), mock.patch("builtins.print") as print_mock:
            self._wait()
        self.assertIn("fallback=claude-native-notify-idle", print_mock.call_args[0][0])

    def test_no_claude_session_env_selects_poll_fallback(self):
        with self.native(identity="missing"), mock.patch("builtins.print") as print_mock:
            self._wait()
        self.assertIn("fallback=poll-fallback", print_mock.call_args[0][0])


def _agent_start_cmd(run_mock):
    """The `herdr agent start …` argv among every herdr call the wrapper makes.

    `start` now also asks herdr about the pane and re-establishes the launcher ingress in
    it, so "the last call" is no longer the launch. Selecting by what the call IS keeps
    these assertions about the launch instead of about call ordering.
    """
    for call in run_mock.call_args_list:
        argv = call[0][0]
        if isinstance(argv, list) and argv[:3] == ["herdr", "agent", "start"]:
            return argv
    raise AssertionError("no `herdr agent start` call: %r"
                         % [c[0][0] for c in run_mock.call_args_list])


class StartTest(_TmpRootMixin, unittest.TestCase):
    def test_overlong_name_is_explained_before_any_pane_or_launch_action(self):
        name = "hearting-fleetaudit-structure-cx-1010"
        with mock.patch.object(peer_steward.subprocess, "run", return_value=_herdr_json({"error": {"code": "invalid_agent_name"}})) as run, \
             mock.patch("builtins.print") as printed:
            self.assertEqual(peer_steward.main(["start", name, "--kind", "codex",
                                               "--beside", "w1:p0"]), 1)
        run.assert_not_called()
        self.assertIn("reason=agent-name-too-long", printed.call_args[0][0])
        self.assertIn("max_length=32", printed.call_args[0][0])
        self.assertIn("최대 32자", printed.call_args[0][0])

    def test_name_at_the_32_character_limit_still_reaches_start(self):
        with mock.patch.object(peer_steward, "_start_in_pane", return_value=0) as start:
            self.assertEqual(self._start(name="p" * 32), 0)
        self.assertEqual(start.call_args[0][0].name, "p" * 32)

    def test_herdr_agent_name_keeps_valid_names_and_slugs_the_rest(self):
        slug = peer_steward._herdr_agent_name
        self.assertEqual(slug("peer-c"), "peer-c")
        self.assertEqual(slug("p" * 32), "p" * 32)
        for display in ("새 세션", "두 번째 칸", "a" * 40):
            made = slug(display)
            self.assertRegex(made, r"^[A-Za-z0-9._-]{1,32}$", display)
        self.assertNotEqual(slug("새 세션"), slug("두 번째 칸"))
        # An empty or whitespace-only name passes through unchanged, exactly as
        # before: herdr refuses it rather than a session starting unnamed.
        self.assertEqual(slug(""), "")
        self.assertEqual(slug("   "), "   ")

    def test_retire_target_resolves_a_korean_display_name_by_its_slug(self):
        slug = peer_steward._herdr_agent_name("새 세션")
        agent = {"agent": "claude", "agent_session": {"value": "sid-child"},
                 "name": slug, "pane_id": "w1:pM", "agent_status": "idle"}

        def fake_run(argv, **_kwargs):
            if argv[-1] == "새 세션":
                return _herdr_json({"error": {"code": "agent_not_found"}})
            if argv[-1] == slug:
                return _herdr_json({"result": {"agent": agent}})
            raise AssertionError(argv)

        with mock.patch.object(peer_steward.subprocess, "run", side_effect=fake_run) as run_mock:
            state, ident, _code, _reason = peer_steward._retire_target("새 세션")
        self.assertEqual(state, "idle")
        self.assertEqual(ident["pane"], "w1:pM")
        self.assertEqual([call[0][0][-1] for call in run_mock.call_args_list],
                         ["새 세션", slug])

    def test_resolve_target_resolves_a_korean_display_name_by_its_slug(self):
        slug = peer_steward._herdr_agent_name("새 세션")
        agent = {"agent": "codex", "agent_session": {"value": "thread-1"},
                 "name": slug, "pane_id": "w1:pM"}

        def fake_run(argv, **_kwargs):
            if argv[-1] == slug:
                return _herdr_json({"result": {"agent": agent}})
            return _herdr_json({"error": {"code": "agent_not_found"}})

        with mock.patch.object(peer_steward, "_surface_missing", return_value=False), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=fake_run):
            self.assertEqual(peer_steward._resolve_target("새 세션"),
                             ("codex", "thread-1", slug))

    def test_a_pane_address_never_retries_slugged(self):
        with mock.patch.object(peer_steward.subprocess, "run",
                               return_value=_herdr_json(
                                   {"error": {"code": "agent_not_found"}})) as run_mock:
            state, _ident, _code, _reason = peer_steward._retire_target("w1:pZ")
        self.assertEqual(state, "agent-not-found")
        self.assertEqual(run_mock.call_count, 1)

    def test_a_korean_display_name_reaches_herdr_slugged_but_stays_on_the_receipt(self):
        self._ingress()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=_idle_shell_run) as run_mock, \
             mock.patch.object(peer_steward, "_pane_is_managed", return_value=False):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                peer_steward.main(["start", "새 세션", "--kind", "codex", "--pane", "w1:pM"])
        launched = _agent_start_cmd(run_mock)
        self.assertRegex(launched[3], r"^[A-Za-z0-9._-]{1,32}$")
        self.assertNotEqual(launched[3], "새 세션")
        self.assertIn("name=새 세션", out.getvalue())

    def test_a_refused_argument_says_which_character_and_the_way_that_works(self):
        def herdr(argv, **kwargs):
            if argv[1:3] == ["agent", "start"]:
                return _herdr_json({"error": {"code": "invalid_agent_argument",
                                              "message": "agent arguments cannot be encoded safely"}})
            if argv[1:3] == ["agent", "get"]:
                return _herdr_json({"error": {"code": "agent_not_found"}})
            return _idle_shell_run(argv, **kwargs)

        for text, words in (("로그를 읽어라\n까닭을 찾아라", "줄바꿈이 있습니다"), ("a\x07b", "제어 문자")):
            out = io.StringIO()
            with self.subTest(words=words), mock.patch.object(peer_steward.shutil, "which", return_value="herdr"), \
                 mock.patch.object(peer_steward.subprocess, "run", side_effect=herdr), \
                 contextlib.redirect_stdout(out):
                self.assertEqual(self._start(agent_args=[text]), 1)
                for expected in ("reason=invalid_agent_argument", words, "--body-file <파일>"):
                    self.assertIn(expected, out.getvalue())
                self.assertNotIn(text, out.getvalue())

    def _start(self, name="peer-c", kind="claude", pane="w1:pM", permission_mode=None, agent_args=None):
        argv = ["start", name, "--kind", kind, "--pane", pane]
        if permission_mode:
            argv += ["--permission-mode", permission_mode]
        if agent_args:
            argv += ["--"] + list(agent_args)
        return peer_steward.main(argv)

    def _ingress(self, kind="codex"):
        """A real wrapper on disk, so the existence check has something to find."""
        bindir = self.tmp_root / "codex-home" / ".harness" / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        wrapper = bindir / kind
        wrapper.write_text("#!/bin/sh\nexec true\n")
        wrapper.chmod(0o755)
        os.environ["CODEX_HOME"] = str(self.tmp_root / "codex-home")
        self.addCleanup(os.environ.pop, "CODEX_HOME", None)
        return str(bindir)

    def test_the_launcher_ingress_is_re_established_in_the_pane_first(self):
        """Only hearting's wrapper reaches the managed entry, and only the managed entry
        writes the session record — so a pane whose PATH misses the wrapper produces a
        session with no identity anywhere.

        A shell reads its startup files once. Measured 2026-09-10: `command -v codex` in a
        pane whose shell started 2026-08-24 — a week before the ingress was installed —
        answered with the vendor binary, while a pane opened 2026-09-09 answered with the
        wrapper. Nothing can reach the old pane afterwards; the profile cannot touch a
        running process. The launch can.
        """
        bindir = self._ingress()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=_idle_shell_run) as run_mock:
            peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        argvs = [c[0][0] for c in run_mock.call_args_list]
        sends = [a for a in argvs if a[:3] == ["herdr", "pane", "send-text"]]
        self.assertEqual(len(sends), 1, argvs)
        self.assertIn(bindir, sends[0][-1])
        self.assertTrue(sends[0][-1].startswith("export PATH="))
        # ... and it has to be typed BEFORE the launch, or the launch resolves the old PATH.
        self.assertLess(argvs.index(sends[0]),
                        argvs.index(_agent_start_cmd(run_mock)))
        self.assertIn(["herdr", "pane", "send-keys", "w1:pM", "Enter"], argvs)

    def test_a_pane_already_running_an_agent_is_never_typed_into(self):
        # Text sent to an occupied pane lands in that agent's prompt, not a shell.
        self._ingress()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=_herdr_json({"result": {"pane": {"agent": "codex"}}})) as run_mock:
            peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        argvs = [c[0][0] for c in run_mock.call_args_list]
        self.assertEqual([a for a in argvs if a[:3] == ["herdr", "pane", "send-text"]], [])

    def test_a_harness_with_no_wrapper_gets_nothing_typed_on_its_behalf(self):
        # Claude and OpenCode have no launcher wrapper; there is no PATH to fix.
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=_idle_shell_run) as run_mock:
            peer_steward.main(["start", "peer-c", "--kind", "claude", "--pane", "w1:pM"])
        argvs = [c[0][0] for c in run_mock.call_args_list]
        self.assertEqual([a for a in argvs if a[:3] == ["herdr", "pane", "send-text"]], [])
        self.assertEqual([a for a in argvs if a[:3] == ["herdr", "pane", "get"]], [])

    def test_an_uninstalled_wrapper_is_not_put_on_anyones_path(self):
        os.environ["CODEX_HOME"] = str(self.tmp_root / "no-such-home")
        self.addCleanup(os.environ.pop, "CODEX_HOME", None)
        self.assertIsNone(peer_steward._managed_ingress_dir("codex"))

    def test_the_receipt_says_whether_the_session_came_up_managed(self):
        import io
        import contextlib
        self._ingress()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=_idle_shell_run), \
             mock.patch.object(peer_steward, "_pane_is_managed", return_value=False):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertIn("managed=false", out.getvalue())

    def test_a_managed_launch_says_so(self):
        import io
        import contextlib
        self._ingress()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=_idle_shell_run), \
             mock.patch.object(peer_steward, "_pane_is_managed", return_value=True):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertIn("managed=true", out.getvalue())

    def test_the_managed_check_reads_the_entry_process_not_only_its_children(self):
        """`codex-managed-entry.py` sets `AGENT_CODEX_MANAGED_GATEWAY` for the app-server
        and TUI client it spawns, NOT for itself. Looking only for that variable on the
        pane's foreground process reported `managed=false` for a launch that really was
        managed — caught end-to-end 2026-09-10, after the unit tests were already green."""
        info = {"result": {"process_info": {"foreground_processes": [
            {"pid": 1, "argv": ["/usr/bin/python3",
                                "/x/utilities/codex-managed-entry.py", "--codex", "/y/codex"]}]}}}
        with mock.patch.object(peer_steward.subprocess, "run",
                               return_value=_herdr_json(info)):
            self.assertIs(peer_steward._pane_is_managed("w1:pM"), True)

    def test_a_plain_vendor_process_is_reported_unmanaged(self):
        info = {"result": {"process_info": {"foreground_processes": [
            {"pid": 999999999, "argv": ["codex", "--dangerously-bypass-approvals-and-sandbox"]}]}}}
        with mock.patch.object(peer_steward.subprocess, "run",
                               return_value=_herdr_json(info)):
            self.assertIs(peer_steward._pane_is_managed("w1:pM"), False)

    def test_an_unreadable_pane_is_unknown_not_a_verdict(self):
        # Claiming "unmanaged" because herdr did not answer would be a guess wearing a
        # receipt's clothes.
        with mock.patch.object(peer_steward.subprocess, "run",
                               side_effect=OSError("herdr gone")):
            self.assertIsNone(peer_steward._pane_is_managed("w1:pM"))

    def test_cwd_reaches_the_agent_that_can_take_one(self):
        """`herdr agent start` has no cwd option, so the launched agent inherits the
        PANE's directory. `--cwd` used to be passed only to this CLI process: a session
        must honor `--cwd` instead of silently using the pane directory."""
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            rc = peer_steward.main(["start", "peer-c", "--kind", "codex",
                                    "--pane", "w1:pM", "--cwd", str(self.tmp_root)])
        self.assertEqual(rc, 0)
        cmd = _agent_start_cmd(run_mock)
        self.assertIn("--cd", cmd)
        self.assertIn(os.path.realpath(str(self.tmp_root)), cmd)

    def test_claude_cwd_is_quoted_and_applied_in_the_idle_pane_before_start(self):
        import shlex
        def fake_run(argv, **kwargs):
            if argv[:3] == ["herdr", "pane", "get"]:
                return _herdr_json({"result": {"pane": {}}})
            if argv[:3] == ["herdr", "pane", "wait-output"]:
                self.assertEqual(argv[argv.index("--timeout") + 1], "15000")
                self.assertEqual(kwargs["timeout"], 16)
                time.sleep(0.025)  # later than the old erroneous 15 ms budget
                return _herdr_json({"result": {"pane": {}}})
            if argv[:3] == ["herdr", "pane", "process-info"]:
                return _idle_shell_run(argv, **kwargs)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=fake_run) as run_mock:
            rc = peer_steward.main(["start", "peer-c", "--kind", "claude",
                                    "--pane", "w1:pM", "--cwd", str(self.tmp_root)])
        self.assertEqual(rc, 0)
        argvs = [c[0][0] for c in run_mock.call_args_list]
        send = next(argv for argv in argvs if argv[:3] == ["herdr", "pane", "send-text"])
        self.assertEqual(send[-1], "cd -- " + shlex.quote(os.path.realpath(str(self.tmp_root))))
        ready = next(argv for argv in argvs if argv[:3] == ["herdr", "pane", "wait-output"])
        self.assertLess(argvs.index(ready), argvs.index(send))
        self.assertLess(argvs.index(send), argvs.index(_agent_start_cmd(run_mock)))

    def test_shell_prompt_glyphs_and_past_prompt_are_distinct(self):
        screens = [
            (" user@mgpu-a1  /home/example/projects/ProjectA  ↱ main ± ", True),
            ("host ~/project $ ", True), ("#\n\n", True), ("% ", True), ("❯ ", True),
            ("host $\nrunning command\n", False),
            ("host \nDownloading 42%\n", False),
            ("host $ echo hi", False),
            ("host $\nTrust this folder?\n1. Yes\n2. No", False),
        ]
        for screen, expected in screens:
            with self.subTest(screen=screen):
                def wait(argv, **kwargs):
                    self.assertEqual(argv[:5], ["herdr", "pane", "wait-output", "w1:pM", "--regex"])
                    matched = re.search(argv[5], screen) is not None
                    return subprocess.CompletedProcess(argv, 0 if matched else 1, "", "")
                with mock.patch.object(peer_steward.subprocess, "run", side_effect=wait):
                    self.assertEqual(peer_steward._wait_for_shell_prompt("w1:pM"), expected)

    def test_shell_wait_keeps_explicit_milliseconds_and_default_seconds(self):
        for milliseconds, expected_ms, expected_seconds in [(None, "15000", 16), (2750, "2750", 3.75), (0, "0", 1)]:
            with self.subTest(milliseconds=milliseconds), \
                 mock.patch.object(peer_steward, "_herdr_get_timeout", return_value=15), \
                 mock.patch.object(peer_steward.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                self.assertTrue(peer_steward._wait_for_shell_prompt("w1:pM", milliseconds))
                argv = run.call_args.args[0]
                self.assertEqual(argv[argv.index("--timeout") + 1], expected_ms)
                self.assertEqual(run.call_args.kwargs["timeout"], expected_seconds)

    def test_old_prompt_busy_form_and_trust_receive_no_bootstrap_or_start(self):
        for screen, reason in [
            ("host $\ncommand still running", "pane-busy"),
            ("host \nSelect an option\n1. Continue\n2. Cancel", "pane-busy"),
            ("host $\nDo you trust the contents of this folder?", "native-trust-wait"),
        ]:
            with self.subTest(screen=screen):
                calls = []
                def busy(argv, **kwargs):
                    calls.append(argv)
                    if argv[:3] == ["herdr", "pane", "process-info"]:
                        return _herdr_json({"result": {"process_info": {
                            "pane_id": "w1:pM", "shell_pid": 101,
                            "foreground_process_group_id": 202,
                            "foreground_processes": [{"pid": 202, "argv": ["busy"]}],
                        }}})
                    if argv[:3] == ["herdr", "agent", "read"]:
                        return subprocess.CompletedProcess(argv, 0, screen, "")
                    # Even a stale successful wait receipt must not authorize input.
                    return _herdr_json({"result": {"pane": {}}})
                with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                     mock.patch.object(peer_steward.subprocess, "run", side_effect=busy), \
                     mock.patch("builtins.print") as output:
                    rc = peer_steward.main(["start", "peer-c", "--kind", "claude", "--pane", "w1:pM", "--cwd", str(self.tmp_root)])
                self.assertEqual(rc, 1)
                self.assertIn("reason=" + reason, output.call_args.args[0])
                self.assertFalse(any(a[:3] in (["herdr", "pane", "send-text"], ["herdr", "pane", "send-keys"], ["herdr", "agent", "start"]) for a in calls))

    def test_occupancy_changed_during_wait_does_not_receive_bootstrap(self):
        gets = 0
        calls = []
        def changed(argv, **kwargs):
            nonlocal gets
            calls.append(argv)
            if argv[:3] == ["herdr", "pane", "get"]:
                gets += 1
                return _herdr_json({"result": {"pane": {} if gets == 1 else {"agent": "claude"}}})
            return _idle_shell_run(argv, **kwargs)
        with mock.patch.object(peer_steward.subprocess, "run", side_effect=changed):
            self.assertEqual(peer_steward._ensure_pane_ingress("w1:pM", "claude", str(self.tmp_root)), "pane-occupied")
        self.assertEqual(gets, 2)
        self.assertFalse(any(a[:3] in (["herdr", "pane", "send-text"], ["herdr", "pane", "send-keys"]) for a in calls))

    def test_unreadable_or_error_pane_never_reaches_wait_or_input(self):
        payloads = [[], {"result": "invalid"}, {"result": {"pane": None}},
                    {"error": {"code": "unavailable"}, "result": {"pane": {}}}]
        for payload in payloads:
            with self.subTest(payload=payload), \
                 mock.patch.object(peer_steward.subprocess, "run", return_value=_herdr_json(payload)) as run:
                self.assertEqual(peer_steward._ensure_pane_ingress("w1:pM", "claude", str(self.tmp_root)), "pane-unknown")
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][:3], ["herdr", "pane", "get"])

    def test_unknown_or_foreign_foreground_receives_no_bootstrap(self):
        infos = [None, {},
            {"pane_id": "w1:pOther", "shell_pid": 101, "foreground_process_group_id": 101, "foreground_processes": [{"pid": 101}]},
            {"pane_id": "w1:pM", "shell_pid": 101, "foreground_process_group_id": None, "foreground_processes": []},
            {"pane_id": "w1:pM", "shell_pid": True, "foreground_process_group_id": 101, "foreground_processes": [{"pid": 101}]},
            {"pane_id": "w1:pM", "shell_pid": 101, "foreground_process_group_id": 101, "foreground_processes": []},
            {"pane_id": "w1:pM", "shell_pid": 101, "foreground_process_group_id": 101, "foreground_processes": [{"pid": False}]},
        ]
        for info in infos:
            with self.subTest(info=info):
                calls = []
                def unknown(argv, **kwargs):
                    calls.append(argv)
                    if argv[:3] == ["herdr", "pane", "process-info"]:
                        return _herdr_json({"result": {"process_info": info}})
                    return _herdr_json({"result": {"pane": {}}})
                with mock.patch.object(peer_steward.subprocess, "run", side_effect=unknown):
                    self.assertEqual(peer_steward._ensure_pane_ingress("w1:pM", "claude", str(self.tmp_root)), "pane-unknown")
                self.assertFalse(any(a[:3] in (["herdr", "pane", "send-text"], ["herdr", "pane", "send-keys"]) for a in calls))
        for failure in (OSError("unavailable"), subprocess.TimeoutExpired(["herdr"], 5)):
            with self.subTest(failure=type(failure).__name__), \
                 mock.patch.object(peer_steward.subprocess, "run", side_effect=failure):
                self.assertEqual(peer_steward._pane_foreground_shell("w1:pM"), "pane-unknown")

    def test_opencode_uses_the_interactive_positional_project_argument(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            rc = peer_steward.main(["start", "peer-c", "--kind", "opencode",
                                    "--pane", "w1:pM", "--cwd", str(self.tmp_root)])
        self.assertEqual(rc, 0)
        cmd = _agent_start_cmd(run_mock)
        self.assertIn(os.path.realpath(str(self.tmp_root)), cmd[cmd.index("--") + 1:])
        self.assertNotIn("--cwd", cmd)

    def _scoped_tui_config(self):
        scoped = Path(os.environ["HOME"]) / ".config" / "opencode" / "tui"
        scoped.mkdir(parents=True, exist_ok=True)
        target = scoped / "hearting-owned-tui.json"
        target.write_text('{"$schema": "https://opencode.ai/tui.json", "plugin": ["./hearting-tui-identity.ts"]}\n',
                          encoding="utf-8")
        return str(target)

    def test_opencode_start_exports_scoped_tui_config_before_launch(self):
        import contextlib
        import io
        scoped = self._scoped_tui_config()
        out = io.StringIO()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=_idle_shell_run) as run_mock, \
             contextlib.redirect_stdout(out):
            rc = peer_steward.main(["start", "peer-c", "--kind", "opencode", "--pane", "w1:pM"])
        self.assertEqual(rc, 0)
        argvs = [c[0][0] for c in run_mock.call_args_list]
        sends = [a for a in argvs if a[:3] == ["herdr", "pane", "send-text"]]
        self.assertEqual(len(sends), 1, argvs)
        self.assertIn("OPENCODE_TUI_CONFIG=", sends[0][-1])
        self.assertIn(scoped, sends[0][-1])
        self.assertLess(argvs.index(sends[0]),
                        argvs.index(_agent_start_cmd(run_mock)))
        self.assertIn(["herdr", "pane", "send-keys", "w1:pM", "Enter"], argvs)
        self.assertIn("tui_scoped=exported", out.getvalue())
        # The launch argv itself gains no new flag: the config travels in the pane env.
        cmd = _agent_start_cmd(run_mock)
        self.assertNotIn("OPENCODE_TUI_CONFIG", " ".join(cmd))

    def test_scoped_export_keeps_an_explicit_override_already_in_the_pane(self):
        # The captured prelaunch line runs in an isolated child shell: an
        # explicit user value survives, an unset value takes the scoped file.
        scoped = self._scoped_tui_config()
        line = "export OPENCODE_TUI_CONFIG=${OPENCODE_TUI_CONFIG:-%s}" % scoped
        keep = subprocess.run(["sh", "-c", line + '; printf %s "$OPENCODE_TUI_CONFIG"'],
                              capture_output=True, text=True, timeout=10,
                              env={"OPENCODE_TUI_CONFIG": "/user/tui.json", "PATH": os.environ["PATH"]})
        self.assertEqual(keep.stdout, "/user/tui.json")
        fill = subprocess.run(["sh", "-c", line + '; printf %s "$OPENCODE_TUI_CONFIG"'],
                              capture_output=True, text=True, timeout=10,
                              env={"PATH": os.environ["PATH"]})
        self.assertEqual(fill.stdout, scoped)

    def test_opencode_start_without_scoped_config_proceeds_and_notes_missing(self):
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                side_effect=_idle_shell_run) as run_mock, \
             contextlib.redirect_stdout(out):
            rc = peer_steward.main(["start", "peer-c", "--kind", "opencode", "--pane", "w1:pM"])
        self.assertEqual(rc, 0)
        argvs = [c[0][0] for c in run_mock.call_args_list]
        self.assertEqual([a for a in argvs if a[:3] == ["herdr", "pane", "send-text"]], [])
        self.assertIn("tui_scoped=missing", out.getvalue())
        _agent_start_cmd(run_mock)

    def test_pane_input_waits_for_shell_readiness_and_times_out_without_start(self):
        self._ingress()
        calls = []
        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[:3] == ["herdr", "pane", "wait-output"]:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="timeout")
            return _herdr_json({"result": {"pane": {}}})
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=fake_run), \
             mock.patch("builtins.print") as output:
            rc = peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertEqual(rc, 1)
        self.assertIn("reason=shell-readiness-timeout", output.call_args[0][0])
        self.assertFalse(any(argv[:3] == ["herdr", "pane", "send-text"] for argv in calls))
        self.assertFalse(any(argv[:3] == ["herdr", "agent", "start"] for argv in calls))

    def test_native_folder_trust_wait_is_explicit_and_unknown_screens_stay_unknown(self):
        trust = peer_steward._screen_lines("Trust this folder? Continue only if you trust this project.")
        unknown = peer_steward._screen_lines("Press Enter to continue")
        self.assertEqual(peer_steward._native_trust_reason("codex", trust), "native-trust-wait")
        self.assertIsNone(peer_steward._native_trust_reason("codex", unknown))

    def test_started_process_waits_for_native_trust_without_claiming_ready(self):
        import contextlib
        import io
        calls = []
        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[:3] == ["herdr", "agent", "start"]:
                return _herdr_json(_agent_json("codex", "thread-9", "peer-c"))
            if argv[:3] == ["herdr", "agent", "read"]:
                return subprocess.CompletedProcess(argv, 0,
                    stdout="Trust this folder? Do you trust this project?", stderr="")
            if argv[:3] == ["herdr", "pane", "process-info"]:
                return _herdr_json({"result": {"process_info": {"foreground_processes": []}}})
            return _herdr_json({"result": {"pane": {}}})
        out = io.StringIO()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=fake_run), \
             contextlib.redirect_stdout(out):
            rc = peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertEqual(rc, 0)
        self.assertIn("started=true", out.getvalue())
        self.assertIn("ready=false reason=native-trust-wait", out.getvalue())
        self.assertFalse(any(argv[:3] == ["herdr", "pane", "send-text"] for argv in calls))

    def test_codex_hook_review_start_reports_not_ready_without_answering_the_form(self):
        import contextlib
        import io
        calls = []
        screen = _codex_capture("cap-inline80.txt")
        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv[:3] == ["herdr", "agent", "start"]:
                return _herdr_json(_agent_json("codex", "thread-review", "peer-c"))
            if argv[:3] == ["herdr", "agent", "read"]:
                return subprocess.CompletedProcess(argv, 0, stdout=screen, stderr="")
            if argv[:3] == ["herdr", "pane", "process-info"]:
                return _herdr_json({"result": {"process_info": {"foreground_processes": []}}})
            return _herdr_json({"result": {"pane": {}}})
        out = io.StringIO()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=fake_run), \
             contextlib.redirect_stdout(out):
            rc = peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertEqual(rc, 0)
        self.assertIn("ready=false reason=native-trust-wait", out.getvalue())
        self.assertFalse(any(argv[:3] in (["herdr", "pane", "send-text"],
                                         ["herdr", "pane", "send-keys"])
                             for argv in calls))

    def test_a_cwd_that_is_not_a_directory_never_reaches_herdr(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run") as run_mock:
            rc = peer_steward.main(["start", "peer-c", "--kind", "codex",
                                    "--pane", "w1:pM",
                                    "--cwd", str(self.tmp_root / "nope")])
        self.assertEqual(rc, 1)
        run_mock.assert_not_called()

    def test_no_cwd_leaves_the_launch_exactly_as_it_was(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertNotIn("--cd", _agent_start_cmd(run_mock))

    def test_the_receipt_says_when_the_launch_produced_no_identity(self):
        """A successful launch stays successful when shared identity is unknown."""
        import io
        import contextlib
        from fleet import session_tags
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=_herdr_json(_agent_json("codex", "herdr-claim", "peer-c"))), \
             mock.patch.object(peer_steward, "_process_session", return_value=None) as resolve, \
             mock.patch.object(session_tags, "assign_observed") as assign:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertEqual(rc, 0)
        resolve.assert_called_once_with("w1:pM", "codex")
        self.assertIn("started=true", out.getvalue())
        self.assertIn("session_id=-", out.getvalue())
        assign.assert_not_called()
        self.assertNotIn("session_bind=", out.getvalue())

    def test_the_receipt_uses_only_the_shared_resolver_identity(self):
        import io
        import contextlib
        from fleet import session_tags
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=_herdr_json(_agent_json("codex", "herdr-claim", "peer-c"))), \
             mock.patch.object(peer_steward, "_process_session", return_value="proven-thread") as resolve, \
             mock.patch.object(session_tags, "_inventory", side_effect=AssertionError("start census")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM"])
        self.assertEqual(rc, 0)
        resolve.assert_called_once_with("w1:pM", "codex")
        self.assertIn("session_id=proven-thread", out.getvalue())
        self.assertIsNotNone(session_tags.assigned_tag("codex", "proven-thread"))
        self.assertIsNone(session_tags.assigned_tag("codex", "herdr-claim"))

    def test_exact_start_remains_successful_and_numberless_during_writer_contention(self):
        import io
        import contextlib
        import fcntl
        from fleet import session_tags
        path = session_tags._path()
        path.parent.mkdir(parents=True)
        for harness in ("claude", "codex", "opencode"):
            with path.with_suffix(".lock").open("a") as lock, \
                 mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                 mock.patch.object(peer_steward.subprocess, "run", return_value=_herdr_json(
                     _agent_json(harness, "proven-session", "peer"))), \
                 mock.patch.object(peer_steward, "_process_session", return_value="proven-session"), \
                 mock.patch.object(session_tags, "_inventory", side_effect=AssertionError("start census")):
                fcntl.flock(lock, fcntl.LOCK_EX)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = peer_steward.main(["start", "peer", "--kind", harness, "--pane", "w1:pM"])
            self.assertEqual(rc, 0)
            self.assertIn("started=true", out.getvalue())
            self.assertIn("session_id=proven-session", out.getvalue())
            self.assertFalse(path.exists())

    def test_name_is_the_positional_right_after_start(self):
        """herdr `agent start <NAME> --kind --pane`: the name is a required positional.
        Without it herdr answers `unknown option: claude` and starts nothing, while the
        wrapper still printed started=false and recorded a `[start]` steer (measured
        2026-09-03 during the F-100 comms test)."""
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            self._start(name="peer-c", kind="claude", pane="w1:pM")
        cmd = _agent_start_cmd(run_mock)
        self.assertEqual(cmd[:6], ["herdr", "agent", "start", "peer-c", "--kind", "claude"])
        self.assertEqual(cmd[6:8], ["--pane", "w1:pM"])

    def test_default_bypass_prepends_claude_flag(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            rc = self._start(kind="claude")
        self.assertEqual(rc, 0)
        cmd = _agent_start_cmd(run_mock)
        self.assertIn("--permission-mode", cmd)
        self.assertIn("bypassPermissions", cmd)

    def test_default_bypass_prepends_codex_flag(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            self._start(kind="codex")
        cmd = _agent_start_cmd(run_mock)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)

    def test_codex_start_keeps_shared_daemon_and_caller_args_without_update_override(self):
        user_args = ["--remote", "unix:///tmp/caller-codex.sock"]
        for mode in ("bypass", "inherit"):
            with self.subTest(mode=mode), \
                    mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                    mock.patch.object(peer_steward.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
                self._start(kind="codex", permission_mode=mode, agent_args=user_args)
                cmd = _agent_start_cmd(run_mock)
                passed = cmd[cmd.index("--") + 1:]
                self.assertNotIn("check_for_update_on_startup=false", passed)
                self.assertIn(user_args, [passed[i:i + len(user_args)]
                                          for i in range(len(passed) - len(user_args) + 1)])
                self.assertEqual(passed.count("--no-daemon"), 0)
                if mode == "bypass":
                    self.assertIn("--dangerously-bypass-approvals-and-sandbox", passed)
                else:
                    self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", passed)
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                mock.patch.object(peer_steward.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            self._start(kind="claude")
        self.assertNotIn("check_for_update_on_startup=false", _agent_start_cmd(run_mock))

    def test_default_bypass_prepends_opencode_flag(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            self._start(kind="opencode")
        cmd = _agent_start_cmd(run_mock)
        self.assertIn("--auto", cmd)

    def test_inherit_prepends_zero_flags(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            self._start(kind="claude", permission_mode="inherit")
        cmd = _agent_start_cmd(run_mock)
        self.assertNotIn("bypassPermissions", cmd)
        self.assertNotIn("--permission-mode", cmd)

    def test_record_and_typed_line_emitted(self):
        with mock.patch("builtins.print") as print_mock, \
             mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")):
            self._start(name="peer-d", kind="claude")
        line = print_mock.call_args[0][0]
        self.assertIn("started=true", line)
        self.assertIn("agent=claude", line)
        self.assertIn("name=peer-d", line)
        recs = self._all_records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["kind"], "steer")
        self.assertEqual(recs[0]["summary"], "[start] peer-d kind=claude mode=bypass")
        self.assertEqual(recs[0]["delivery"]["surface"], "herdr")

    def test_start_that_launched_marks_the_launcher_with_source_start(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        started = json.dumps({"result": {"agent": {"agent_session": {"value": "child-sid"}}}})
        with mock.patch("builtins.print"), \
             mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout=started, stderr="")), \
             mock.patch.object(peer_steward, "_process_session", return_value="child-sid"):
            self.assertEqual(self._start(name="peer-e", kind="codex"), 0)
        markers = peer_steward.peer_message.read_steward_markers()
        self.assertEqual(set(markers), {("claude", "sid-steward")})
        entry = markers[("claude", "sid-steward")]["targets"]["child-sid"]
        self.assertEqual((entry["harness"], entry["name"], entry["kind"], entry["source"]),
                         ("codex", "peer-e", "start", "start"))
        self.assertEqual(entry["session_id"], "child-sid")

    def test_start_that_herdr_refused_marks_nothing(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        with mock.patch("builtins.print"), \
             mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="boom")):
            self.assertEqual(self._start(name="peer-f", kind="claude"), 1)
        self.assertEqual(peer_steward.peer_message.read_steward_markers(), {})

    def test_start_with_an_error_body_or_no_agent_block_marks_nothing(self):
        """Review round 1 #9: exit 0 alone is not a launch."""
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        for stdout, expect in ((json.dumps({"error": {"code": "pane_busy"}}), "started=false"),
                               ("", "started=true"), ("not json", "started=true")):
            with self.subTest(stdout=stdout):
                with mock.patch("builtins.print") as print_mock, \
                     mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                     mock.patch.object(peer_steward.subprocess, "run",
                                       return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")):
                    self.assertEqual(self._start(name="peer-g", kind="codex"), 1 if expect == "started=false" else 0)
                self.assertIn(expect, print_mock.call_args[0][0])
                self.assertEqual(peer_steward.peer_message.read_steward_markers(), {})

    def test_herdr_missing_exit_4(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value=None):
            rc = self._start()
        self.assertEqual(rc, 4)

    def test_herdr_missing_start_says_so_once_and_queues_no_retry(self):
        # No herdr is permanent for this session: a retained start notice would only ask
        # the caller to repeat a start that cannot succeed.
        import contextlib
        import io
        output = io.StringIO()
        with mock.patch.object(peer_steward.shutil, "which", return_value=None), \
             mock.patch.object(peer_steward, "_retain_start_failure") as retain, \
             contextlib.redirect_stdout(output):
            self.assertEqual(peer_steward.main(["start", "helper", "--kind", "claude"]), 4)
        retain.assert_not_called()
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("started=false reason=herdr-not-found agent=claude name=helper pane=- "))

    def test_started_false_when_herdr_start_fails(self):
        with mock.patch("builtins.print") as print_mock, \
             mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="boom")):
            rc = self._start()
        self.assertEqual(rc, 1)
        line = print_mock.call_args[0][0]
        self.assertIn("started=false", line)

    def test_start_failure_explains_name_collision_and_bounded_fallbacks(self):
        for error, rc, stderr, reason in (
            ({"code": "agent_name_taken"}, 0, "private detail", "agent_name_taken"),
            ({"code": "bad code\nwith details"}, 0, "private detail", "herdr-start-error"),
            ("unstructured error", 0, "private detail", "herdr-start-error"),
            (None, 2, "private detail", "herdr-stderr-private-detail"),
            (None, 2, "", "herdr-start-failed"),
            (None, 2, "\x1b[31mName too long\x1b[0m\nprivate second line",
             "herdr-stderr-name-too-long"),
            (None, 2, "A" * 120 + "\nprivate second line", "herdr-stderr-" + "a" * 80),
        ):
            with self.subTest(error=error), mock.patch("builtins.print") as output, \
                 mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                 mock.patch.object(peer_steward.subprocess, "run", return_value=subprocess.CompletedProcess(
                     [], rc, stdout=json.dumps({"error": error}), stderr=stderr)):
                self._start()
                line = output.call_args[0][0]
                self.assertIn("started=false", line)
                self.assertIn(f"reason={reason} herdr_rc={rc}", line)
                self.assertNotIn("private detail", line)
                self.assertNotIn("private second line", line)
                self.assertNotIn("\n", line)
                self.assertFalse(any(ord(char) < 32 or ord(char) == 127 for char in line))
                diagnostic = re.search(r"\breason=([^ ]+)", line).group(1)
                self.assertRegex(diagnostic, r"^[a-z0-9_-]+$")
                if diagnostic.startswith("herdr-stderr-"):
                    self.assertLessEqual(len(diagnostic.removeprefix("herdr-stderr-")), 80)

    def test_start_with_first_text_keeps_herdr_code_but_hides_stderr(self):
        for error, expected in (({"code": "agent_name_taken"}, "agent_name_taken"),
                                (None, "herdr-start-failed")):
            with self.subTest(error=error), mock.patch("builtins.print") as output, \
                 mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                 mock.patch.object(peer_steward.subprocess, "run", return_value=subprocess.CompletedProcess(
                     [], 1, stdout=json.dumps({"error": error}), stderr="secret-first-message")):
                self._start(agent_args=["secret-first-message"])
            line = output.call_args[0][0]
            self.assertIn("reason=" + expected, line)
            self.assertNotIn("secret-first-message", line)

    def test_agent_args_pass_through_after_prefix_flags(self):
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run_mock:
            self._start(kind="claude", agent_args=["--extra-flag"])
        cmd = _agent_start_cmd(run_mock)
        self.assertIn("--extra-flag", cmd)
        self.assertLess(cmd.index("bypassPermissions"), cmd.index("--extra-flag"))



# ---------------------------------------------------------------------------
# SD-122 (10) detached steward watch — A56-1..A56-4, A56-7
# ---------------------------------------------------------------------------

_FAKE_HERDR = r'''#!/usr/bin/env python3
"""A Herdr that must never be called by communication or watch paths.

It records every call and answers like an unreachable server, so a stray call both
shows in the call log (which every watch test asserts is empty) and cannot help.
"""
import os, sys

log = os.environ.get("FAKE_HERDR_CALLLOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(" ".join(sys.argv[1:]) + "\n")
sys.stderr.write('{"error": {"code": "server_unavailable"}}')
sys.exit(1)
'''








class SupervisedPromptContractTest(_TmpRootMixin, unittest.TestCase):
    """The supervisor sender is internal: no CLI flag, keyword-only, mutually exclusive."""

    def test_prompt_cli_exposes_no_sender_or_source_flag(self):
        args = peer_steward.build_parser().parse_args(["prompt", "w1:p2", "body"])
        self.assertFalse(hasattr(args, "sender"))
        self.assertFalse(hasattr(args, "source"))
        for flag in ("--sender", "--from", "--from-session"):
            with self.subTest(flag=flag), self.assertRaises(SystemExit):
                peer_steward.build_parser().parse_args(
                    ["prompt", "w1:p2", "body", flag, "x"])

    def test_sender_is_keyword_only_and_conflicts_with_a_producer_binding(self):
        import inspect
        parameter = inspect.signature(peer_steward.cmd_prompt).parameters["sender"]
        self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
        args = peer_steward.build_parser().parse_args(["prompt", "w1:p2", "body"])
        with self.assertRaisesRegex(ValueError, "producer-binding-with-sender"):
            peer_steward.cmd_prompt(args, producer_binding={}, sender={
                "harness": "claude", "session_id": "predecessor", "pane": "w1:p1"})

    def test_retain_failure_is_off_only_when_the_supervised_path_asks(self):
        args = peer_steward.build_parser().parse_args(
            ["start", "grid", "--kind", "codex", "--beside", "w1:p0"])
        with mock.patch.object(peer_steward, "_start_request", return_value=1), \
             mock.patch.object(peer_steward, "_retain_start_failure") as retain:
            self.assertEqual(peer_steward.cmd_start(args, retain_failure=False), 1)
        retain.assert_not_called()
        with mock.patch.object(peer_steward, "_start_request", return_value=1), \
             mock.patch.object(peer_steward, "_retain_start_failure") as retain:
            self.assertEqual(peer_steward.cmd_start(args), 1)
        retain.assert_called_once()


class SharedDaemonCodexStartTest(_TmpRootMixin, unittest.TestCase):
    """Exercise the real steward start path with Codex's shared defaults."""

    def _start(self, agent_args, *, proof=None, herdr_sid="herdr-claim"):
        import contextlib
        import io

        def fake_run(argv, **kwargs):
            if argv[:3] == ["herdr", "agent", "start"]:
                return _herdr_json(_agent_json("codex", herdr_sid, argv[3]))
            return _idle_shell_run(argv, **kwargs)

        output = io.StringIO()
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=fake_run) as run_mock, \
             patch_split(peer_steward, "_managed_ingress_dir", return_value=None), \
             mock.patch.object(peer_steward, "_pane_is_managed", return_value=False), \
             mock.patch.object(peer_steward, "_process_session", return_value=proof) as resolver, \
             contextlib.redirect_stdout(output):
            rc = peer_steward.main(["start", "peer-c", "--kind", "codex", "--pane", "w1:pM",
                                    "--", *agent_args])
        self.assertEqual(rc, 0)
        resolver.assert_called_once_with("w1:pM", "codex")
        return output.getvalue(), _agent_start_cmd(run_mock)

    @staticmethod
    def _typed(command):
        return command[command.index("--") + 1:]

    def test_fresh_start_keeps_shared_default_and_does_not_inject_no_daemon(self):
        out, command = self._start([], proof=None, herdr_sid="untrusted-start-response")
        self.assertNotIn("--no-daemon", self._typed(command))
        self.assertIn("started=true", out)
        self.assertIn("session_id=-", out)
        self.assertNotIn("session_bind=", out)

    def test_explicit_no_daemon_and_remote_arguments_are_preserved_once(self):
        for args, expected in (
            (["--no-daemon"], ["--no-daemon"]),
            (["--remote", "unix:///tmp/explicit-codex.sock"],
             ["--remote", "unix:///tmp/explicit-codex.sock"]),
            (["--no-daemon", "--remote=unix:///tmp/explicit-codex.sock"],
             ["--no-daemon", "--remote=unix:///tmp/explicit-codex.sock"]),
        ):
            with self.subTest(args=args):
                _out, command = self._start(args)
                typed = self._typed(command)
                self.assertIn(expected, [typed[i:i + len(expected)]
                                         for i in range(len(typed) - len(expected) + 1)])
                self.assertEqual(typed.count("--no-daemon"), args.count("--no-daemon"))

    def test_resume_and_fork_targets_are_forwarded_without_reshaping(self):
        thread = "01000013-0000-7000-8000-00000000001b"
        for args in (["resume", thread], ["fork", thread]):
            with self.subTest(args=args):
                _out, command = self._start(args)
                typed = self._typed(command)
                self.assertIn(args, [typed[i:i + len(args)]
                                     for i in range(len(typed) - len(args) + 1)])
                self.assertNotIn("--no-daemon", typed)


class _WatchMixin(_TmpRootMixin):
    """Real subprocesses, real files, only `herdr` faked."""

    def setUp(self):
        super().setUp()
        # Keep one real fixture-owned identity across CLI
        # and shared-runner observations. os.getppid() changes at every hop.
        self.shell = subprocess.Popen(
            ["/bin/sleep", "3600"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        self.addCleanup(self._stop_fixture_shell)
        # Registered after the tmp-dir cleanup so it runs first (LIFO): every runner and
        # fake-herdr child is dead before the directory it writes into is removed.
        self.addCleanup(fixture_processes.reap, str(self.tmp_root),
                        fifo=str(self.tmp_root / "release.fifo"))
        self.bin = self.tmp_root / "fakebin"
        self.bin.mkdir()
        census_home = self.tmp_root / "home" / ".claude"
        (census_home / "sessions").mkdir(parents=True, exist_ok=True)
        (census_home / ".statusline").mkdir(parents=True, exist_ok=True)
        _spawn_fixture_claude(self, 600, dict(os.environ))
        fake = self.bin / "herdr"
        fake.write_text(_FAKE_HERDR)
        fake.chmod(0o755)
        self.calllog = self.tmp_root / "calls.log"
        self.fifo = self.tmp_root / "release.fifo"
        os.mkfifo(self.fifo)
        self.watch_root = peer_steward.peer_message.peer_state_root() / "peer-watches"
        # The target every watch below observes: a real native session and its own
        # registry record. In this process the production procfs reader is restored.
        real_sessions = mock.patch.object(peer_address, "native_sessions", _REAL_NATIVE_SESSIONS)
        real_sessions.start()
        self.addCleanup(real_sessions.stop)
        self.seat = _NativeSeat(self, sid="sid-peer", status="idle")
        self.target = "claude:sid-peer"
        # Registered last, so it runs first: nothing may have reached Herdr.
        self.addCleanup(self._assert_no_herdr)

    # Herdr calls a test accepts by prefix. Only a caller that itself runs in a Herdr window
    # (`HERDR_PANE_ID`) lets `_steward_seat` read its own pane; a test that runs such a caller
    # names the call here so it stays visible instead of being masked. A /clear follow reads Fleet's
    # screen (`herdr agent list`) once; the tests that make one count it. Every other caller,
    # including a Codex caller with no window, reaches Herdr zero times.
    herdr_allowed = ()

    def _assert_no_herdr(self):
        calls = self.calllog.read_text().splitlines() if self.calllog.exists() else []
        stray = [call for call in calls if not call.startswith(tuple(self.herdr_allowed))]
        self.assertEqual(stray, [], "a communication or watch path called Herdr")

    def native_seat(self, sid, *, pane="w1:p9", status="idle", server=None):
        return _NativeSeat(self, sid=sid, pane=pane, status=status, server=server)

    def _stop_fixture_shell(self):
        if self.shell.poll() is None:
            self.shell.terminate()
            try:
                self.shell.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.shell.kill()
                self.shell.wait(timeout=3)

    def _env(self, mode="idle", session_id="steward-1", with_herdr=True):
        env = dict(os.environ)
        for key in tuple(env):
            if key.startswith(("AGENT_DISPATCH_", "AGENT_SESSION_", "AGENT_RUNTIME_",
                               "HERDR_", "FAKE_HERDR_")):
                env.pop(key, None)
        for key in (
            "AGENT_SESSION_ID", "AGENT_SESSION_ROLE", "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
            "OPENCODE_SESSION_ID", "OPENCODE_DISPATCH_SLUG",
        ):
            env.pop(key, None)
        env["AGENT_DISPATCH_JOBS"] = str(self.jobs_path)
        env["AGENT_PEER_LEDGER_ROOT"] = str(self.tmp_root)
        env["FAKE_HERDR_CALLLOG"] = str(self.calllog)
        # `held` is a target mid-turn.
        self.seat.set("working" if mode in {"held", "checkpoint"} else "idle")
        env["CLAUDE_CODE_SESSION_ID"] = session_id
        base = env.get("PATH", "")
        env["PATH"] = (str(self.bin) + os.pathsep + base) if with_herdr else "/nonexistent"
        return env

    def _run(self, *argv, env=None, timeout=30, **kw):
        return subprocess.run(
            [sys.executable, str(_HERE / "peer-steward.py"), *argv],
            capture_output=True, text=True, env=env or self._env(), timeout=timeout, **kw
        )

    def _fields(self, line):
        out = {}
        for token in line.strip().split():
            key, sep, value = token.partition("=")
            if sep:
                out[key] = value
        return out

    def _wake_runner(self):
        store = peer_steward.peer_obligations.ObligationStore()
        with contextlib.suppress(Exception):
            peer_steward.shared_readiness.wake_runner(store.root)


class ClosedTargetNoticeTest(unittest.TestCase):
    """What counts as a listed window that closed: open at the last pass, its process gone now, and gone on nowhere."""

    STEWARD, TARGET = ("claude", "sid-steward"), ("codex", "sid-target")

    def passes(self, *after, dead=(41,), end="no-handover", moves=False, retired_by=None):
        """The texts told over one pass with both windows open and one per list of ``after`` (session, pid)."""
        import dispatch_seat_handover as handover
        import session_notice
        windows, told = {}, []
        role = {"holder": {"harness": self.STEWARD[0], "sid": self.STEWARD[1]},
                "targets": [{"harness": self.TARGET[0], "session_id": self.TARGET[1], "name": "target"}]}
        store = mock.Mock()
        store.list.return_value = [{"intent": {"identity": {"session_id": self.TARGET[1]},
                                               "requester": {"session_id": retired_by}}}] if retired_by else []
        follows = SimpleNamespace(state=end, harness="codex", session_id="sid-next")
        both = [(*self.STEWARD, 40), (*self.TARGET, 41)]
        with mock.patch.object(peer_steward, "process_start_ticks", return_value="7"), \
                mock.patch("dispatch_contract.process_identity_disposition",
                           side_effect=lambda pid, _start: "dead" if pid in dead else "live"), \
                mock.patch.object(handover, "resolved_steward_relations", return_value=[role]), \
                mock.patch.object(handover, "resolve_recipient", return_value=follows), \
                mock.patch.object(peer_steward, "_window_moves", return_value=moves), \
                mock.patch.object(peer_steward.peer_message, "peer_alias", return_value="[?]"), \
                mock.patch.object(session_notice, "notify",
                                  side_effect=lambda *who, **said: told.append((who, said["text"]))):
            for sessions in (both, *after):
                rows = None if sessions is None else [dict(harness=h, sid=sid, pid=pid) for h, sid, pid in sessions]
                with mock.patch.object(peer_steward, "_pass_native_sessions", return_value=rows):
                    peer_steward._tell_closed_targets(store, windows, object())
        return told

    def test_a_window_whose_process_ended_is_told_once(self):
        alone = [(*self.STEWARD, 40)]
        said = [(self.STEWARD, "Window target has closed. (codex:sid-target)")]
        self.assertEqual(self.passes(alone, alone), said)
        self.assertEqual(self.passes(None, alone), said, "a pass that could not read the windows forgets none")
        self.assertEqual(self.passes(alone, retired_by="sid-other"), said, "somebody else closed it")

    def test_what_is_no_close_is_not_told(self):
        alone = [(*self.STEWARD, 40)]
        for why, after, options in (
                ("the same process goes on under another id", [*alone, ("codex", "sid-next", 41)], {"dead": ()}),
                ("a confirmed successor is open", [*alone, ("codex", "sid-next", 42)], {"end": "confirmed"}),
                ("it went to another server", alone, {"moves": True}),
                ("this steward retired it", alone, {"retired_by": self.STEWARD[1]}),
                ("the steward is gone too", [], {"dead": (40, 41)}),
                ("it is open in another window", [*alone, (*self.TARGET, 43)], {})):
            with self.subTest(why):
                self.assertEqual(self.passes(after, after, **options), [])


class WatchListTest(_WatchMixin, unittest.TestCase):
    """`watch` puts a session on the caller's list and ends; only the shared runner, already there, tells of its end."""

    def entries(self, steward="steward-1"):
        return (peer_steward.peer_message.read_steward_markers().get(("claude", steward)) or {}).get("targets") or {}

    def watches(self):
        return [row for row in self._all_records() if row["kind"] == "watch"]

    def observers(self):
        return [entry for entry in os.listdir("/proc") if entry.isdigit() and b"__watch-run" in self._argv(entry)
                and str(self.tmp_root).encode() in self._argv(entry)]

    @staticmethod
    def _argv(pid):
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return b""

    def notices(self, steward="steward-1"):
        """The Hearting notices kept for ``steward`` about its targets' windows."""
        found = []
        for path in (self.jobs_path.parent / "pending-delivery").glob("*/delivery-*.json"):
            receipt = json.loads(path.read_text()).get("receipt") or {}
            if receipt.get("subject") == "steward-target":
                found.append(receipt["text"])
        return found

    def wait_until(self, check, seconds=40):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = check()
            if found:
                return found
            self._wake_runner()
            time.sleep(0.2)
        return check()

    def test_a_target_is_listed_with_no_process_and_its_closed_window_is_told_once(self):
        env = self._env("held")
        self.native_seat("steward-1", pane="w1:p1")
        proc = self._run("watch", self.target, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line, after = proc.stdout.splitlines()
        self.assertEqual(line, "state=listed agent=claude session_id=sid-peer name=sid-peer pane=w1:p9")
        self.assertIn("steward check", after)
        entry = self.entries()["sid-peer"]
        self.assertEqual((entry["harness"], entry["name"], entry["pane"], entry["kind"], entry["source"]),
                         ("claude", "sid-peer", "w1:p9", "watch", "watch"))
        self.assertEqual([(row["to"]["session_id"], row["delivery"]["status"]) for row in self.watches()], [("sid-peer", "sent")])
        self.assertEqual((self.observers(), self.watch_root.exists()), ([], False))
        self.seat.set("idle")                                    # a turn that ends tells nothing any more
        store = peer_steward.peer_obligations.ObligationStore()
        self.assertTrue(self.wait_until(lambda: (store.root / "readiness-v1" / "runner.json").exists()))
        time.sleep(3)                                            # a pass or two of the runner sees the window open
        self.assertEqual(self.notices(), [])
        self.seat.end()
        self.assertEqual(self.wait_until(self.notices), ["Window sid-peer has closed. (claude:sid-peer)"])
        for _pass in range(5):
            self._wake_runner()
            time.sleep(0.3)
        self.assertEqual((len(self.notices()), self.observers(), self.watch_root.exists()), (1, [], False))

    def test_a_name_a_window_and_the_session_id_are_one_entry(self):
        env = self._env("held")
        self.assertIn("state=listed ", self._run("watch", self.target, env=env).stdout)
        for alias in ("w1:p9", "claude:sid-peer"):
            with self.subTest(alias=alias):
                again = self._run("watch", alias, env=env)
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertTrue(again.stdout.startswith("state=already-listed agent=claude session_id=sid-peer "), again.stdout)
        self.assertEqual((set(self.entries()), len(self.watches())), ({"sid-peer"}, 1))

    def test_two_calls_at_once_leave_one_entry(self):
        env, start = self._env("held"), threading.Barrier(2)

        def register(target):
            start.wait(timeout=10)
            return self._run("watch", target, env=env)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result(timeout=30) for future in [
                pool.submit(register, target) for target in (self.target, "w1:p9")]]
        for result in results:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(set(self.entries()), {"sid-peer"})

    def test_a_target_on_another_server_keeps_that_server(self):
        self.native_seat("sid-second", server="second")
        proc = self._run("watch", "claude:sid-second", env=self._env("held"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.entries()["sid-second"]["server"], "second")

    def test_the_options_of_earlier_releases_are_taken_and_said_to_do_nothing(self):
        proc = self._run("watch", self.target, "--until", "idle", "--timeout", "600000", "--wake", "hook", "--ref", "r1",
                         env=self._env("held"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(" ignored=--until,--timeout,--wake,--ref ", proc.stdout.splitlines()[0])
        self.assertEqual(set(self.entries()), {"sid-peer"})

    def test_a_target_that_is_not_there_is_refused_and_leaves_nothing(self):
        for target in ("ghost", "w1:p77"):
            with self.subTest(target=target):
                proc = self._run("watch", target, env=self._env("held"))
                self.assertEqual(proc.returncode, 4, proc.stdout)
                self.assertIn("native-target-", proc.stdout)
        self.assertEqual((self.entries(), self.watch_root.exists()), ({}, False))

    def test_a_caller_with_no_session_and_a_full_repository_change_nothing_and_say_why(self):
        env = self._env("held")
        env.pop("CLAUDE_CODE_SESSION_ID")
        proc = self._run("watch", self.target, env=env)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (1, "steward-target=unchanged reason=no-session-identity"))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "sid-steward"}), \
                mock.patch.object(peer_steward, "_mark_observed", return_value={"status": "limited", "written": False, "reason": None}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(peer_steward.main(["watch", self.target]), 1)
        self.assertEqual(out.getvalue().strip(), "steward-target=unchanged harness=claude session_id=sid-peer reason=limited")

    def test_it_needs_no_herdr(self):
        failing = self.tmp_root / "failing-herdr-bin"
        failing.mkdir()
        (failing / "herdr").write_text("#!/bin/sh\nexit 1\n")
        (failing / "herdr").chmod(0o755)
        for label, path in (("absent", "/nonexistent"), ("failing", os.pathsep.join((str(failing), "/usr/bin", "/bin")))):
            for window in ("", "w1:p5"):
                with self.subTest(herdr=label, window=window):
                    env = self._env("held", with_herdr=False)
                    env.update(PATH=path, CLAUDE_CODE_SESSION_ID=f"steward-{label}-{bool(window)}", HERDR_PANE_ID=window)
                    proc = self._run("watch", self.target, env=env)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertTrue(proc.stdout.startswith("state=listed "), proc.stdout)

    def test_an_observer_an_earlier_release_left_ends_once_asked_and_its_files_stay(self):
        child = ("import signal, sys, time\nsignal.signal(signal.SIGUSR1, lambda *_: sys.exit(7))\n"
                 "print('ready', flush=True)\ntime.sleep(60)\n")
        running = {}
        self.watch_root.mkdir(parents=True)
        for name in ("open", "told", "another-process"):
            process = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE)
            self.addCleanup(process.stdout.close)
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
            process.stdout.readline()
            start = peer_steward.process_start_ticks(process.pid) if name != "another-process" else "1"
            (self.watch_root / f"{name}.json").write_text(json.dumps({
                "watch_id": name, "agent": {"harness": "claude", "session_id": "sid-peer", "pane": "w1:p9"},
                "watcher": {"pid": process.pid, "pid_start": start}}), encoding="utf-8")
            running[name] = process
        (self.watch_root / "told.receipt.json").write_text("{}", encoding="utf-8")
        before = {path.name: path.read_bytes() for path in self.watch_root.iterdir()}
        peer_steward._end_old_watch_observers()
        self.assertEqual(running["open"].wait(timeout=10), 7)
        self.assertEqual([running[name].poll() for name in ("told", "another-process")], [None, None])
        kept = {path.name: path.read_bytes() for path in self.watch_root.iterdir()}
        asked = json.loads(kept.pop("open.observation.json"))
        self.assertEqual((asked["state"], asked["reason"]), ("terminal_pending", "target-released"))
        self.assertEqual(kept, before)
        self.assertEqual(peer_steward.main(["__watch-run", "--watch-id", "open"]), 0)   # one more an old runner starts

    def test_product_modules_contain_no_sleep_or_poll_loop(self):
        """The user-facing constraint, asserted rather than left to review.

        Checked against the AST, not the raw text: a comment explaining why a
        loop is bounded must not be able to fail the guard, and a `sleep`
        hidden in a string must not be able to pass it.
        """
        import ast

        def violations(source, *, bounded_ui):
            tree = ast.parse(source)
            parents = {child: parent for parent in ast.walk(tree)
                       for child in ast.iter_child_nodes(parent)}
            background_backoff = {"_run_obligations": "delay"}

            def enclosing_function(node):
                parent = parents.get(node)
                while parent is not None:
                    if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        return parent.name
                    parent = parents.get(parent)
                return None

            found = []
            for node in ast.walk(tree):
                if (isinstance(node, ast.While) and isinstance(node.test, ast.Constant)
                        and node.test.value is True):
                    if enclosing_function(node) not in background_backoff:
                        found.append((node.lineno, "unbounded while"))
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                sleeping = (isinstance(func, ast.Attribute) and func.attr == "sleep"
                            or isinstance(func, ast.Name) and func.id == "sleep")
                if not sleeping:
                    continue
                background = background_backoff.get(enclosing_function(node))
                if background:
                    if (isinstance(func, ast.Attribute) and func.attr == "sleep"
                            and isinstance(func.value, ast.Name) and func.value.id == "time"
                            and len(node.args) == 1 and isinstance(node.args[0], ast.Name)
                            and node.args[0].id == background):
                        continue
                    found.append((node.lineno, "background observer sleep is not bounded backoff"))
                    continue
                branch, parent = node, parents.get(node)
                bounded = False
                while parent is not None:
                    if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef,
                                           ast.Lambda, ast.ClassDef, ast.For, ast.AsyncFor)):
                        break
                    if isinstance(parent, ast.While):
                        test = parent.test
                        if (bounded_ui and branch in parent.body
                                and isinstance(test, ast.Compare)
                                and len(test.ops) == len(test.comparators) == 1
                                and isinstance(test.ops[0], ast.Lt)
                                and isinstance(test.left, ast.Call)
                                and not test.left.args and not test.left.keywords
                                and isinstance(test.left.func, ast.Attribute)
                                and test.left.func.attr == "monotonic"
                                and isinstance(test.left.func.value, ast.Name)
                                and test.left.func.value.id == "time"
                                and isinstance(test.comparators[0], ast.Name)):
                            deadline = test.comparators[0].id
                            bounded = not any(
                                isinstance(inner, ast.Name) and inner.id == deadline
                                and isinstance(inner.ctx, (ast.Store, ast.Del))
                                for statement in parent.body for inner in ast.walk(statement)
                            )
                        break
                    branch, parent = parent, parents.get(parent)
                if not bounded:
                    found.append((node.lineno, "sleep outside fixed monotonic deadline body"))
            return found

        # Structural examples exercise the guard itself; function names grant
        # nothing, and a deadline cannot be refreshed inside its observed loop.
        bounded = "while time.monotonic() < deadline:\n    time.sleep(.05)\n"
        self.assertEqual(violations(bounded, bounded_ui=True), [])
        self.assertTrue(violations(bounded, bounded_ui=False))
        self.assertEqual(violations("text = 'time.sleep(1)'  # while True\n", bounded_ui=True), [])
        for forbidden in (
            "time.sleep(1)\n",
            "while True:\n    pass\n",
            "while ready():\n    time.sleep(1)\n",
            "while time.time() < deadline:\n    time.sleep(1)\n",
            "while time.monotonic() <= deadline:\n    time.sleep(1)\n",
            "while time.monotonic() < deadline:\n    pass\nelse:\n    time.sleep(1)\n",
            "while time.monotonic() < deadline:\n    deadline = time.monotonic() + 1\n    time.sleep(1)\n",
            "while time.monotonic() < deadline:\n    def later():\n        time.sleep(1)\n",
            "while time.monotonic() < deadline:\n    for event in events():\n        time.sleep(1)\n",
            "while time.monotonic() < deadline:\n    while ready():\n        time.sleep(1)\n",
        ):
            with self.subTest(source=forbidden):
                self.assertTrue(violations(forbidden, bounded_ui=True))

        # peer-steward.py and the modules it is split into (peer_steward_*.py).
        parts = [path.name for path in sorted(_HERE.glob("peer_steward_*.py"))
                 if "Split out of `peer-steward.py`" in path.read_text()]
        for name in ("peer-steward.py", *parts):
            path = (_HERE / name).resolve()
            self.assertTrue(path.exists(), f"{name} missing")
            source = path.read_text()
            self.assertEqual(violations(source, bounded_ui=True),
                             [], f"{path.name}: foreground waits are fixed-deadline and task observers are event-driven")
            if name == "peer-steward.py":
                self.assertIn("delay = min(15.0, delay * 1.7)", source)


class HerdrServerEnvironmentTest(unittest.TestCase):
    def test_a_server_choice_drops_a_socket_path_bound_to_another_endpoint(self):
        module = peer_steward
        foreign = module._herdr_env_for_server("fourth", {
            "HERDR_SOCKET_PATH": "/default.sock"})
        self.assertEqual(foreign["AGENT_HERDR_SESSION"], "fourth")
        self.assertNotIn("HERDR_SOCKET_PATH", foreign)
        exact = module._herdr_env_for_server("fourth", {
            "AGENT_HERDR_SESSION": "default", "HERDR_SESSION": "fourth",
            "HERDR_SOCKET_PATH": "/fourth.sock"})
        self.assertEqual(exact["HERDR_SOCKET_PATH"], "/fourth.sock")
        agent_conflict = module._herdr_env_for_server("fourth", {
            "AGENT_HERDR_SESSION": "default", "HERDR_SESSION": "fourth",
            "HERDR_SOCKET_PATH": "/fourth.sock"})
        self.assertEqual(agent_conflict["HERDR_SOCKET_PATH"], "/fourth.sock")
        back_to_default = module._herdr_env_for_server("default", {
            "HERDR_SESSION": "fourth", "HERDR_SOCKET_PATH": "/fourth.sock"})
        self.assertNotIn("HERDR_SOCKET_PATH", back_to_default)
        self.assertNotIn("AGENT_HERDR_SESSION", back_to_default)
        same_default = module._herdr_env_for_server("default", {
            "AGENT_HERDR_SESSION": "fourth", "HERDR_SOCKET_PATH": "/default.sock"})
        self.assertEqual(same_default["HERDR_SOCKET_PATH"], "/default.sock")

class RetireReleasesClosedSessionTest(unittest.TestCase):
    """A retired session lets go of its roles, once the pane is closed."""

    IDENT = {"harness": "claude", "session_id": "sid-retired", "name": "old", "pane": "w1:p9",
             "server": "default"}

    def setUp(self):
        patcher = mock.patch.object(peer_steward, "_retire_followup_successor_pane", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ready(self, **kwargs):
        return peer_steward._retire_followup_ready({"id": "d"}, dict(self.IDENT), "completed-retire",
                                                   None, **kwargs)

    def test_follow_up_releases_the_retired_sessions_roles_and_records_the_summary(self):
        summary = {"roles": 1, "marker": "removed"}
        with mock.patch.object(peer_steward.peer_message, "release_closed_session",
                               return_value=summary) as release:
            record = {}
            self.assertTrue(self.ready(summary=record))
        release.assert_called_once_with("claude", "sid-retired", reason="retired")
        self.assertEqual(json.loads(record["steward_release"]), summary)

    def test_a_transient_failure_keeps_the_follow_up_pending_for_retry(self):
        with mock.patch.object(peer_steward.peer_message, "release_closed_session",
                               side_effect=OSError("busy")):
            self.assertFalse(self.ready())

    def test_any_other_failure_never_blocks_the_follow_up(self):
        with mock.patch.object(peer_steward.peer_message, "release_closed_session",
                               side_effect=RuntimeError("steward-release-relation-unresolved")):
            record = {}
            self.assertTrue(self.ready(summary=record))
        self.assertEqual(json.loads(record["steward_release"]), {"error": "RuntimeError"})

    def test_an_identity_without_a_session_releases_nothing(self):
        with mock.patch.object(peer_steward.peer_message, "release_closed_session") as release:
            self.assertTrue(peer_steward._retire_followup_ready(
                {"id": "d"}, {**self.IDENT, "session_id": "-"}, "completed-retire", None))
        release.assert_not_called()

def _agent_json(harness, sid, name, status="idle"):
    return {"id": "cli:agent:get", "result": {"agent": {
        "agent": harness, "agent_status": status, "name": name, "pane_id": "w1:pX",
        "agent_session": ({"agent": harness, "kind": "id", "value": sid} if sid else None)}}}


# --- clear (session-tidy auto-clear) ---------------------------------------------------

RULE = "─" * 40
CLAUDE_EMPTY = "\x1b[0m\x1b[38;2;80;80;80m❯ \x1b[0m\x1b[38;2;255;255;255m[earlier message]\x1b[0m\n\n" \
    + RULE + "\n❯ \r\n" + RULE + "\n  \U0001f4c1 proj │ main\n  bypass permissions on\n"
CLAUDE_SUGGESTION = "❯ earlier\n\n" + RULE + "\n❯ \x1b[2mrun the tests again\x1b[0m\n" + RULE + "\n  footer\n"
CLAUDE_DRAFT = "❯ earlier\n\n" + RULE + "\n❯ half typed text\n" + RULE + "\n  footer\n"
CLAUDE_DRAFT_SECOND_LINE = RULE + "\n❯ \x1b[2m\x1b[0m\n  second line of a draft\n" + RULE + "\n  footer\n"
CLAUDE_FORM = "Do you want to proceed?\n ❯ 1. Yes\n   2. No\n Esc to cancel · Tab to amend\n"
CODEX_EMPTY = "recap line\n\n\n\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n  proj · master · Context 85% used\n"
CODEX_DRAFT = "recap line\n\x1b[1m›\x1b[0m fix the flaky test\n\n  proj · master\n"
CODEX_POPUP = "recap line\n\x1b[1m›\x1b[0m \n  /clear   start a new chat\n  /compact summarize\n"
OPENCODE_EMPTY = "     ▣  Build · Model · 46m\n\n  ┃\n  ┃\n  ┃\n  ┃  Build auto · Model OpenCode Go\n  ╹▀▀▀▀▀\n   /path/to/project\n"
OPENCODE_WIDE_EMPTY = "     \u25a3  Build \u00b7 Model\n\n  \u2503" + " " * 60 + "\n  \u2503" + " " * 60 + "\n  \u2503" + " " * 120 + "/path/to/project:\n  \u2503  Build \u00b7 Model OpenCode Go" + " " * 80 + "main\n  \u2579\u2580\u2580\u2580\u2580\u2580\n"
OPENCODE_DRAFT = "     ▣  Build · Model\n\n  ┃  hello there\n  ┃\n  ┃  Build auto · Model OpenCode Go\n  ╹▀▀▀▀▀\n"
# The token-based form classifier owns the shape; this is the OpenCode question/
# permission surface in the same keymap footer OpenCode prints.
OPENCODE_FORM = "Permission required\n ❯ 1. Allow once\n   2. Always allow\n Esc to cancel · Enter to select\n"
CODEX_FORM = "Permission required\n ❯ 1. Allow once\n   2. Always allow\n Esc to cancel · Enter to select\n"
NO_BOX = "just some output\nwith no prompt box at all\n"
OLD_T = "01000014-0000-7000-8000-00000000001e"


class _ClearWorld:
    """A fake herdr: one pane whose agent record and visible screen change as the test says."""

    def __init__(self, harness="claude", sid="sid-A", status="idle", pane="w1:pX", screens=None,
                 new_sid="sid-B", home_after=None):
        self.harness, self.sid, self.status, self.pane = harness, sid, status, pane
        self.screens = list(screens or [CLAUDE_EMPTY])
        self.new_sid, self.home_after = new_sid, home_after
        self.sent = False
        self.calls = []
        self.prompt_rc = 0
        self.reads = 0
        self.on_send = None

    def agent(self):
        sid = self.new_sid if (self.sent and self.new_sid) else self.sid
        return {"agent": self.harness, "agent_status": self.status, "name": "w", "pane_id": self.pane,
                "agent_session": ({"agent": self.harness, "kind": "id", "value": sid}
                                  if self.harness != "opencode" else None)}

    def run(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[:3] == ["herdr", "agent", "get"] or argv[:3] == ["herdr", "agent", "wait"]:
            return _herdr_json({"id": "x", "result": {"agent": self.agent(), "type": "agent_info"}})
        if argv[:3] == ["herdr", "agent", "read"]:
            if self.sent and self.home_after is not None:
                screen = self.home_after
            else:
                screen = self.screens[min(self.reads, len(self.screens) - 1)]
                self.reads += 1
            return subprocess.CompletedProcess(argv, 0 if screen is not None else 1,
                                               stdout=screen or "", stderr="")
        if argv[:3] == ["herdr", "pane", "process-info"]:
            return _herdr_json({"id": "x", "result": {"process_info": {"foreground_processes": [
                {"name": self.harness, "pid": 4242}]}, "type": "pane_process_info"}})
        if argv[:3] == ["herdr", "agent", "prompt"]:
            if self.prompt_rc == 0:
                self.sent = True
                if self.on_send:
                    self.on_send()
            return subprocess.CompletedProcess(argv, self.prompt_rc, stdout="{}", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    def typed(self):
        return [c for c in self.calls if c[:3] in (["herdr", "agent", "prompt"], ["herdr", "agent", "send-keys"])]


class _ContinueWorld(_ClearWorld):
    """The window after a confirmed clear: herdr's session stays what it says, the prompt answers as told."""

    def __init__(self, harness="claude", herdr_sid="sid-B", screens=None, reply=(0, ""), **kw):
        super().__init__(harness=harness, sid=herdr_sid, new_sid=None, screens=screens or [CLAUDE_EMPTY], **kw)
        self.reply = reply
        self.on_prompt = self.on_wait = None

    def run(self, argv, **kw):
        if argv[:3] == ["herdr", "agent", "prompt"]:
            self.calls.append(list(argv))
            if self.on_prompt:
                self.on_prompt()
            rc, err = self.reply
            return subprocess.CompletedProcess(argv, rc, stdout="{}" if rc == 0 else "", stderr=err)
        if argv[:3] == ["herdr", "agent", "wait"] and self.on_wait:
            self.on_wait()
        return super().run(argv, **kw)


TIMEOUT_REPLY = (1, json.dumps({"error": {"code": "timeout"}}))


class _RetireWorld:
    def __init__(self, harness="codex", status="idle", screen=None, exits=True, sid="old-sid"):
        self.harness, self.status, self.sid = harness, status, sid
        self.screen = screen if screen is not None else {
            "codex": CODEX_EMPTY, "claude": CLAUDE_EMPTY, "opencode": OPENCODE_EMPTY}[harness]
        self.calls, self.gets, self.process_reads = [], 0, 0
        self.sent, self.exits, self.changed = False, exits, False
        self.bad_process = None
        self.post_unknown, self.close_error, self.send_error = False, False, False
        self.final_changed = False

    def agent(self):
        self.gets += 1
        return {"agent": self.harness, "agent_status": self.status, "name": "old",
                "pane_id": "w1:pOld", "agent_session": {"value": "other" if self.changed and self.gets > 1 else self.sid}}

    def info(self):
        self.process_reads += 1
        shell = self.sent and self.exits
        result = {"pane_id": "w1:pOld", "shell_pid": 101,
                  "foreground_process_group_id": 101 if shell else 4242,
                  "foreground_processes": [{"pid": 101 if shell else 4242,
                    "argv": ["/usr/bin/zsh"] if shell else [self.harness],
                    "name": "zsh" if shell else self.harness}]}
        if self.bad_process:
            result.update(self.bad_process)
        if self.final_changed and self.process_reads >= 4:
            result["shell_pid"] = 999
        return result

    def run(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[:3] == ["herdr", "agent", "get"]:
            return _herdr_json({"result": {"agent": self.agent()}})
        if argv[:3] == ["herdr", "agent", "wait"]:
            return _herdr_json({"result": {"agent": self.agent()}})
        if argv[:3] == ["herdr", "agent", "read"]:
            return subprocess.CompletedProcess(argv, 0 if self.screen else 1, stdout=self.screen or "", stderr="")
        if argv[:3] == ["herdr", "pane", "process-info"]:
            return (_herdr_json({"error": {"code": "unavailable"}}) if self.sent and self.post_unknown
                    else _herdr_json({"result": {"process_info": self.info()}}))
        if argv[:3] == ["herdr", "pane", "send-text"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[:3] == ["herdr", "pane", "send-keys"]:
            self.sent = True
            return (subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"error": {"code": "denied"}}), stderr="")
                    if self.send_error else subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))
        if argv[:3] == ["herdr", "pane", "close"]:
            return _herdr_json({"error": {"code": "denied"}} if self.close_error else {"result": {"type": "ok"}})
        raise AssertionError(argv)

    def actions(self):
        return [a for a in self.calls if a[:3] in (["herdr", "pane", "send-text"], ["herdr", "pane", "send-keys"], ["herdr", "pane", "close"])]


def _legacy_notice(harness, sid, *, key, subject, text, jobs, route_id="route-free",
                   required_action="read-notice"):
    """Historical private notice tag and duty, as stored before the zero-attempt writer; no registry row."""
    import hashlib
    import dispatch_pending_delivery as pending
    import session_notice
    receipt = session_notice.validate({"schema_version": 1, "kind": "notice", "key": key,
        "subject": subject, "text": " ".join(text.split())[:600], "required_action": required_action})
    from harness_capabilities import parent_completion
    delivery_id = "delivery-" + hashlib.sha256(f"notice\0{key}".encode()).hexdigest()
    tag = "notice-" + delivery_id.removeprefix("delivery-")[:32]
    root = Path(jobs).parent
    record = pending.read(root, sid, delivery_id)
    if record is None:
        record = pending.create(root, recipient_kind=parent_completion(harness)["carrier"],
            recipient_key=sid, delivery_id=delivery_id, session_generation="",
            session_generation_supported="0", attempt_ids=[tag], parent_attempt_id=tag,
            route_id=route_id, route_node="notice", receipt=receipt,
            receipt_digest=session_notice.receipt_digest(receipt), row_revisions={tag: "notice"}, lineage=[])
    import peer_obligations
    # Historical retention failure leaves the original record for discovery.
    peer_obligations.retain_session_notice(Path(jobs), harness, sid, record)
    return record


_REAL_PREPARE = peer_steward.peer_message.prepare_peer_message


class _PromptProcess:
    """Just enough of `subprocess.Popen` for `_herdr_prompt`'s split error contract."""

    def __init__(self, *, rc=0, payload=None, communicate_error=None, timeout=False):
        self.returncode = rc
        self.args = []
        self.stdout = json.dumps(payload if payload is not None else {})
        self.stderr = ""
        self._communicate_error = communicate_error
        self._timeout = timeout
        self.killed = False

    def communicate(self, _input=None, timeout=None):
        if self._timeout:
            raise subprocess.TimeoutExpired("herdr", timeout)
        if self._communicate_error is not None:
            raise self._communicate_error
        return self.stdout, self.stderr

    def kill(self):
        self.killed = True

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


_REAL_HERDR_PROMPT = peer_steward._herdr_prompt


if __name__ == "__main__":
    unittest.main()
