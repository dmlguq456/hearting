#!/usr/bin/env python3
"""Safe real-process fixtures for parent close; no provider or live project runs."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from types import SimpleNamespace
import base64
import contextlib
import errno
import fcntl
import io
import hashlib
import time
import importlib.util
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dispatch_contract as DC
import route_parent_close as CLOSE
import dispatch_completion_join as JOIN
import dispatch_attempt_policy as POLICY
import workflow_state as WS
import resource_run_registry as RR
import work_start
sys.path.insert(0, str(HERE.parent / "tools"))
import fixture_processes
from split_module_fixture import patch_split


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ROUTE = load("parent_close_route_fixture", "capability-route.py")
SUP = load("parent_close_supervisor_fixture", "workflow-supervisor.py")


class FailedLaunchStopTest(unittest.TestCase):
    def setUp(self):
        self.meta = {"attempt_id": "att-failed-launch", "pid": "41", "pid_start": "900", "pgid": "41"}
        self.fields = ["2026-10-29", "done", "/r", "/w", "worker",
                       ",".join(f"{k}={v}" for k, v in self.meta.items())]
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.patch(DC, "authoritative_process_identities", return_value=(
            DC.AuthoritativeProcessIdentity("local", 41, "900"),))
        self.namespace = self.patch(DC, "attempt_scan_namespace_authority", return_value=True)
        self.authority = self.patch(DC, "exact_process_group_signal_authority", return_value="authoritative")
        self.rows = self.patch(CLOSE, "_rows", return_value={"att-failed-launch": (self.fields, self.meta)})
        self.resources = self.patch(CLOSE, "known_resources", return_value=[])
        self.inventory = self.patch(RR, "scan", return_value=([], []))
        self.group = self.patch(DC, "process_group_observation", return_value=DC.ProcessGroupObservation(
            "populated", ((41, "900", "S"), (42, "901", "S"))))
        self.agents = self.patch(CLOSE, "_agent_processes", return_value=([(41, "900"), (42, "901")], True))
        self.env = self.patch(Path, "read_bytes", return_value=b"AGENT_DISPATCH_ATTEMPT_ID=att-failed-launch\0")
        self.signals = self.patch(CLOSE, "_signal")
        self.clock = self.patch(CLOSE.time, "monotonic", side_effect=[0, .1, .2, .35, .4, .9, .95])
        self.patch(CLOSE.time, "sleep")

    def patch(self, target, name, **kwargs):
        return self.stack.enter_context(patch_split(target, name, **kwargs))

    def run_stop(self):
        CLOSE.stop_failed_launch(Path("/synthetic/jobs.log"), self.fields)

    def test_delayed_term_escalates_exact_descendant_with_existing_boundaries(self):
        self.run_stop()
        self.assertEqual(self.signals.call_args_list, [
            mock.call(42, "901", signal.SIGTERM), mock.call(42, "901", signal.SIGKILL),
            mock.call(42, "901", signal.SIGKILL)])

    def test_reuse_or_nonleader_immediately_before_signal_has_no_fallback(self):
        for reason in ("pid-reused", "non-group-leader", "identity-unverifiable"):
            with self.subTest(reason=reason):
                self.clock.side_effect = [0, .1]
                self.authority.side_effect = ["authoritative", reason]
                self.run_stop()
                self.signals.assert_not_called()

    def test_unknown_namespace_group_or_selection_never_signals(self):
        for kind in ("namespace", "group", "selection"):
            with self.subTest(kind=kind):
                self.clock.side_effect = [0]
                self.namespace.return_value = kind != "namespace"
                self.group.return_value = DC.ProcessGroupObservation(
                    "unverifiable" if kind == "group" else "populated", ((41, "900", "S"),))
                self.agents.return_value = ([(42, "901")], kind != "selection")
                self.run_stop()
                self.signals.assert_not_called()

    def test_resource_compute_setsid_and_other_attempt_tags_preserve_holder(self):
        # The leader must stay live while any protected same-group member lives.
        pairs = [(41, "900"), (43, "902"), (44, "903"), (45, "904"), (46, "905")]
        self.agents.return_value = (pairs, True)
        self.group.return_value = DC.ProcessGroupObservation("populated", tuple((p, s, "S") for p, s in pairs[:3]))
        tag = b"AGENT_DISPATCH_ATTEMPT_ID=att-failed-launch\0"
        self.env.side_effect = [tag, tag+b"HEARTING_RESOURCE_RUN_ID=resource\0",
                               tag+b"HEARTING_COMPUTE_RUN_ID=compute\0",
                               tag+b"HEARTING_RESOURCE_REGISTRY=/unknown/resource\0",
                               b"AGENT_DISPATCH_ATTEMPT_ID=another-attempt\0"]
        self.run_stop()
        self.signals.assert_not_called()

    def test_unknown_resource_inventory_retains_cleanup_without_signals(self):
        self.inventory.return_value = ([], [{"kind": "malformed-registry"}])
        self.assertEqual(CLOSE.stop_failed_launch(Path("/synthetic/jobs.log"), self.fields),
                         "cleanup-resource-unverifiable")
        self.signals.assert_not_called()

    def test_new_branch_in_grace_is_reclassified_and_racing_row_stops_signals(self):
        self.agents.side_effect = [([(41, "900"), (42, "901")], True),
                                  ([(41, "900"), (47, "906")], True)]
        self.rows.side_effect = [{"att-failed-launch": (self.fields, self.meta)}] * 4 + [{}]
        self.run_stop()
        self.assertEqual(self.signals.call_args_list, [mock.call(42, "901", signal.SIGTERM),
                                                     mock.call(47, "906", signal.SIGKILL)])


class DrainWorkflowEmptyProcessesTest(unittest.TestCase):
    def test_no_workflow_processes_settle_without_protected_scan(self):
        # An empty workflow-process set already proves the drain: returning
        # True must not compute the /proc-wide protected set. Counting
        # _protected calls fails on the pre-fix loop, which subtracted first.
        ledger = SimpleNamespace(claims=lambda: {})
        value = {"route": {"route_id": "rt-fixture", "route_hash": "fixture-hash"}}
        with mock.patch.object(CLOSE, "_protected", wraps=CLOSE._protected) as protected:
            self.assertTrue(CLOSE._drain_workflow(value, ledger, [], 0.02, 0.01))
        self.assertEqual(protected.call_count, 0)


class ParentCloseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.jobs = self.base / "dispatch" / "fixture-jobs.log"
        self.jobs.parent.mkdir()
        self.jobs.write_text("")
        self.artifacts = self.output = self.base / ".agent_reports"
        self.artifacts.mkdir()
        self.processes = []
        self.suffix = self.base.name
        self.addCleanup(self.reap)
        self.addCleanup(fixture_processes.reap, str(self.base))
        env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_")
               and key not in {"CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID"}}
        env.update(AGENT_HOME=str(HERE.parent), AGENT_DISPATCH_JOBS=str(self.jobs),
            AGENT_ARTIFACT_ROOT=str(self.artifacts), AGENT_ARTIFACT_CHECKPOINT="off",
            AGENT_RESOURCE_RUN_INDEX=str(self.base / "resource-index.json"),
            XDG_STATE_HOME=str(self.base / "state"), CODEX_THREAD_ID="fixture-parent", COMPUTE_HOSTS_CONFIG=str(self.base / "no-compute.yaml"))
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        tuples = [{"parent_harness": h, "child_harness": h, "parent_transport": "headless",
                   "parent_sandbox": ROUTE.WRAPPER_PARENT_SANDBOXES[h][0], "status": "supported",
                   "launch_authority": "conductor", "probe_source": "fixture",
                   "probe_time": "2026-10-08T00:00:00Z", "failure_class": "",
                   "checked_worktree": str(self.base), "failure_scope": "none",
                   "codex_command": "ok" if h == "codex" else "not-applicable",
                   "retry_on_isolated_worktree": 0} for h in ("claude", "codex", "opencode")]
        self.route = ROUTE.compile_route("autopilot-code", "dev", "standard", self.base,
            self.artifacts, predicates=[], transport="headless", transport_evidence="fixture",
            inline_reason=None, tracking="tracked", dispatch_evidence={"tuples": tuples, "native_subagent": []},
            tracked_gate_evidence={"spec_read": {"satisfied": True, "source": "fixture"},
                "drift_verdict": "within-spec", "workflow_mode": "tracked",
                "artifact_guard": {"satisfied": True, "source": "fixture"}})
        self.path = self.artifacts / ".runtime" / "routes" / (self.route["route_id"] + ".json")
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(self.route))

    def reap(self):
        for process in self.processes:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=5)
            if process.stdout:
                process.stdout.close()

    def aid(self, name):
        return name + "-" + self.suffix

    def process(self, aid, *, ignore_term=False, script=None, env=None):
        script = script or ("import signal,time; " +
            ("signal.signal(signal.SIGTERM,signal.SIG_IGN); " if ignore_term else "") +
            "print('ready',flush=True); time.sleep(300)")
        process = subprocess.Popen([sys.executable, "-c", script], start_new_session=True,
            stdout=subprocess.PIPE, text=True, env={**os.environ, "AGENT_DISPATCH_ATTEMPT_ID": self.aid(aid), **(env or {})})
        self.processes.append(process)
        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
        self.assertEqual(process.stdout.readline().strip(), "ready")
        return process

    def row(self, aid, *, parent=None, process=None, harness="codex", status="open", worktree=None, **extra):
        aid = self.aid(aid)
        parent = self.aid(parent) if parent else None
        meta = {"attempt_schema_version": "2", "dispatch_depth": "2" if parent else "1",
                "transport": "headless", "execution_surface": "registered-headless",
                "fallback_hop": "same-harness-headless",
                "registered_worker": "1", "attempt_id": aid, "harness": harness,
                "launch_claimed": "1" if process else "0"}
        if parent:
            meta.update(parent_attempt_id=parent, route_id=self.route["route_id"],
                        route_hash=self.route["route_hash"], worker_type="stage")
        else:
            meta.update(worker_type="owner", unit="_kernel/owner", parent_sid="fixture-parent",
                owner_route_file=str(self.path), owner_route_id=self.route["route_id"],
                owner_route_hash=self.route["route_hash"], capability="autopilot-code",
                capability_mode="dev", intensity="standard", owner_harness=harness,
                artifact_root=str(self.artifacts))
        if process:
            meta.update(DC.process_launch_identity(process.pid), launch_started="1")
        meta.update(extra)
        DC.validate_attempt_metadata(meta)
        row = "\t".join(["2026-10-08T00:00:00Z", status, str(self.base), str(worktree or self.base), aid,
                         ",".join(k + "=" + str(v) for k, v in meta.items())]) + "\n"
        with self.jobs.open("a") as handle:
            handle.write(row)
        return meta

    def close(self, **kwargs):
        return CLOSE.close(self.route, self.path, jobs=self.jobs, **kwargs)

    def _explicit_jobs_handoff(self):
        import artifact_identity
        import artifact_producer as PRODUCER
        import route_authority as AUTH

        ambient = self.base / "ambient-dispatch" / "jobs.log"
        ambient.parent.mkdir()
        ambient.write_text("")
        os.environ["AGENT_DISPATCH_JOBS"] = str(ambient)
        ids = artifact_identity.IdAllocator()
        PRODUCER.activate(self.artifacts, repository_id=ids.allocate("repository"),
                          artifact_root_id=ids.allocate("artifact_root"),
                          w7={"campaign_id": ids.allocate("campaign")})
        owner = self.row("explicit-owner", harness="codex")
        begun = PRODUCER.begin(
            self.artifacts, route_file=self.path, capability=self.route["capability"],
            intensity=self.route["effective_intensity"], jobs=self.jobs,
            owner_attempt_id=owner["attempt_id"])
        for target in ("owner", "worker"):
            AUTH.record_pin_change(
                self.route, target=target,
                pin={"harness": "claude", "model": None, "effort": None},
                by={"harness": "codex", "session_id": "fixture-parent"},
                source="probe", tuples=[], candidates=[])
        outcome = CLOSE.close(self.route, self.path, jobs=self.jobs,
                              summary=work_start.PIN_HANDOFF_SUMMARY)
        record = PRODUCER.read_cycle_record(self.artifacts, begun["cycle_id"])
        self.assertEqual(outcome["state"], "cancelled", outcome)
        self.assertEqual(CLOSE._rows(self.jobs)[owner["attempt_id"]][1]["failure_class"], "cancelled")
        self.assertNotIn(owner["attempt_id"], CLOSE._rows(ambient))
        self.assertEqual(record["state"], "open", record)
        self.assertIsNotNone(CLOSE.verified_owner_pin_handoff_close(self.route, jobs=self.jobs))
        return begun["cycle_id"], outcome, ambient

    def test_explicit_jobs_handoff_stays_open_on_fresh_close(self):
        cycle_id, _outcome, _ambient = self._explicit_jobs_handoff()
        import artifact_producer as PRODUCER
        self.assertEqual(PRODUCER.read_cycle_record(self.artifacts, cycle_id)["state"], "open")

    def test_explicit_jobs_handoff_stays_open_on_settled_replay(self):
        cycle_id, outcome, _ambient = self._explicit_jobs_handoff()
        replay = CLOSE.close(self.route, self.path, jobs=self.jobs,
                             summary=work_start.PIN_HANDOFF_SUMMARY)
        self.assertEqual(replay, outcome)
        import artifact_producer as PRODUCER
        self.assertEqual(PRODUCER.read_cycle_record(self.artifacts, cycle_id)["state"], "open")

    def terminal_fail_stage(self, *, parent="att-owner", name="att-terminal-fail",
                            status="done", foreground=True, cleanup=True,
                            invalid_foreground=False, cleanup_overrides=None,
                            cleanup_digest=None, pid_ns=None):
        import base64

        attempt_id = self.aid(name)
        external_namespace = "pid:[999999999]"
        metadata = {
            "registered_worker": "1", "launch_claimed": "1", "launch_started": "1",
            "pid_scope": "namespace-local", "pid": "99999996", "pid_start": "123456",
            "pgid": "99999996", "pid_ns": pid_ns or external_namespace,
            "pid_observer_ns": external_namespace,
            "route_node": self.route["nodes"][0]["id"],
            "failure_class": "fail", "note": "worker-failed",
            "completion_marker": "fixture-marker", "delivery_receipt_b64": "fixture-delivery",
        }
        if foreground:
            metadata.update(
                launch_lifecycle="foreground-scoped",
                launch_outcome=("unsealed-foreground-exit" if invalid_foreground
                                else "governed-process-reaped"),
                group_reap_proof=DC.GROUP_REAP_PROOF, group_reap_pgid="99999996")
        child = self.row(name, parent=parent, status=status, **metadata)
        self.assertEqual(child["attempt_id"], attempt_id)
        self.assertEqual(DC._foreground_reap_receipt(child), foreground and not invalid_foreground)
        if cleanup:
            proof = DC.QuiescenceProof(
                True, "cancellation-quiescence-proven", attempt_id, "exact-teardown",
                int(child["pgid"]), "empty", "empty", True,
                DC._cancellation_quiescence_binding_digest(child))
            cleanup_record = DC._cancellation_quiescence_receipt_record(child, proof)
            cleanup_record["receipt_type"] = DC.CLEANUP_RECEIPT_TYPE
            cleanup_record.update(cleanup_overrides or {})
            child.update(
                cleanup_receipt_b64=base64.b64encode(
                    json.dumps(cleanup_record, sort_keys=True).encode()).decode(),
                cleanup_receipt_digest=cleanup_digest or DC._canonical_sha256(cleanup_record),
            )
            DC.annotate_attempt_row(self.jobs, attempt_id, {
                "cleanup_receipt_b64": child["cleanup_receipt_b64"],
                "cleanup_receipt_digest": child["cleanup_receipt_digest"],
            })
        child = CLOSE._rows(self.jobs)[attempt_id][1]
        if cleanup and not cleanup_overrides and not cleanup_digest:
            self.assertEqual(DC._cleanup_receipt_reason(child), "attempt-cleanup-proven")
        if foreground and cleanup and not invalid_foreground:
            self.assertEqual(DC.attempt_process_quiescence(child, terminal_receipt=True).state,
                             "quiescent")
        return child

    def test_terminal_namespace_receipts_settle_fail_without_changing_result(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        child = self.terminal_fail_stage()
        attempt_id = child["attempt_id"]

        result = self.close()

        self.assertNotEqual(result["state"], "termination-pending", result)
        self.assertEqual(result["state"], "cancelled")
        fields, settled = CLOSE._rows(self.jobs)[attempt_id]
        self.assertEqual(fields[1], "done")
        self.assertEqual(settled.get("parent_close_settled"), "1")
        self.assertEqual(settled["failure_class"], "fail")
        self.assertEqual(settled["note"], "worker-failed")
        self.assertEqual(settled["completion_marker"], "fixture-marker")
        self.assertEqual(settled["delivery_receipt_b64"], "fixture-delivery")
        self.assertEqual(set(settled) - set(child), {"parent_close_settled"})
        registry = self.jobs.read_bytes()
        self.assertEqual(self.close(), result)
        self.assertEqual(self.jobs.read_bytes(), registry)

    def test_open_namespace_receipt_stays_pending(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        child = self.terminal_fail_stage(status="open", name="att-open-receipt")
        result = self.close()
        self.assertEqual(result["state"], "termination-pending")
        self.assertIn(child["attempt_id"], result["pending_attempts"])
        fields, current = CLOSE._rows(self.jobs)[child["attempt_id"]]
        self.assertEqual(fields[1], "open")
        self.assertNotIn("parent_close_settled", current)

    def test_open_child_with_unconfirmable_identity_is_marked_and_never_signalled(self):
        self.row("att-owner")  # the owner is already gone; only the child can remain
        child = self.terminal_fail_stage(status="open", name="att-open-unobservable")
        self.assertFalse(DC.authoritative_process_identities(child))
        with mock.patch.object(CLOSE, "_signal") as signalled:
            result = self.close()
        self.assertEqual(result["state"], "termination-pending")
        self.assertEqual(result["pending_attempts"], [child["attempt_id"]])
        self.assertEqual(result["unobservable_attempts"], [child["attempt_id"]])
        self.assertTrue(CLOSE.unobservable_pending(result))
        signalled.assert_not_called()
        fields, current = CLOSE._rows(self.jobs)[child["attempt_id"]]
        self.assertEqual(fields[1], "open")
        self.assertNotIn("parent_close_settled", current)

    def test_open_child_in_this_pid_space_with_a_denied_environment_is_not_marked(self):
        # Review of 816d8d799: the recorder stood outside, but the child runs in this
        # observer's PID space and denies its environment for now (not dumpable; an exec
        # can make it readable again). Its namespace is present, not gone: keep watching.
        self.row("att-owner")
        child = self.terminal_fail_stage(status="open", name="att-open-same-space", foreground=False,
                                         cleanup=False, pid_ns=DC.process_namespace_identity())
        hidden = subprocess.Popen(
            [sys.executable, "-c", "import ctypes, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); "
             "print('ready', flush=True); time.sleep(60)"],
            env={**os.environ, "AGENT_DISPATCH_ATTEMPT_ID": child["attempt_id"]},
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(hidden.stdout.close)
        self.addCleanup(hidden.wait)
        self.addCleanup(hidden.kill)
        self.assertEqual(hidden.stdout.readline().strip(), "ready")
        self.assertEqual(DC.namespace_gone(child), "present")
        self.assertFalse(CLOSE.identity_unobservable(child))
        with mock.patch.object(CLOSE, "_signal") as signalled:
            result = self.close()
        self.assertIn(child["attempt_id"], result.get("pending_attempts", []), result)
        self.assertNotIn("unobservable_attempts", result)
        signalled.assert_not_called()

    def test_open_child_with_a_transient_read_failure_is_not_marked(self):
        self.row("att-owner")  # the owner is already gone; only the child can remain
        child = self.terminal_fail_stage(status="open", name="att-open-transient")
        transient = DC.ProcessGroupObservation("unverifiable", (), "procfs-environ:1:5")
        with patch_split(DC, "attempt_tagged_descendants", return_value=transient):
            result = self.close()
        self.assertEqual(result["state"], "termination-pending")
        self.assertIn(child["attempt_id"], result["pending_attempts"])
        self.assertNotIn("unobservable_attempts", result)
        self.assertFalse(CLOSE.unobservable_pending(result))

    def test_open_child_with_an_identity_is_not_marked_and_keeps_its_stop(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        worker = self.process("att-live-child")
        child = self.row("att-live-child", parent="att-owner", process=worker)
        self.assertTrue(DC.authoritative_process_identities(child))
        self.assertFalse(CLOSE.identity_unobservable(child))
        result = self.close()
        self.assertNotIn("unobservable_attempts", result)
        self.assertEqual(result["state"], "cancelled", result)
        self.assertIsNotNone(worker.wait(timeout=5))

    def test_pending_beyond_unobservable_children_is_not_parked(self):
        self.assertFalse(CLOSE.unobservable_pending(None))
        self.assertFalse(CLOSE.unobservable_pending({"state": "termination-pending", "pending_attempts": ["a", "workflow:r"],
                                                     "unobservable_attempts": ["a"]}))
        self.assertTrue(CLOSE.unobservable_pending({"state": "termination-pending", "pending_attempts": ["a"],
                                                    "unobservable_attempts": ["a"]}))

    def test_terminal_namespace_without_receipt_stays_pending(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        child = self.terminal_fail_stage(name="att-no-receipt", foreground=False, cleanup=False)
        # The recorded namespace still exists: no extinction proof stands in
        # for the missing receipt, on a host observer or inside a sandbox.
        with patch_split(DC, "namespace_gone", return_value="present"):
            result = self.close()
        self.assertEqual(result["state"], "termination-pending")
        self.assertIn(child["attempt_id"], result["pending_attempts"])
        self.assertNotIn("parent_close_settled", CLOSE._rows(self.jobs)[child["attempt_id"]][1])

    def test_invalid_foreground_with_valid_exact_teardown_stays_pending(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        child = self.terminal_fail_stage(name="att-invalid-foreground",
                                         invalid_foreground=True)
        self.assertFalse(DC._foreground_reap_receipt(child))
        self.assertEqual(DC._cleanup_receipt_reason(child), "attempt-cleanup-proven")
        result = self.close()
        self.assertEqual(result["state"], "termination-pending")
        self.assertIn(child["attempt_id"], result["pending_attempts"])
        self.assertNotIn("parent_close_settled", CLOSE._rows(self.jobs)[child["attempt_id"]][1])

    def test_foreign_cleanup_receipt_without_foreground_stays_pending(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        variants = {
            "att-foreign-attempt": {"cleanup_overrides": {"attempt_id": self.aid("att-other")}},
            "att-foreign-route": {"cleanup_overrides": {"route_id": "rt-other"}},
            "att-foreign-hash": {"cleanup_overrides": {"route_hash": "sha256:" + "1" * 64}},
            "att-foreign-node": {"cleanup_overrides": {"node_or_group_leg": "other-node"}},
            "att-foreign-binding": {"cleanup_overrides": {"binding_digest": "sha256:" + "2" * 64}},
            "att-wrong-digest": {"cleanup_digest": "sha256:" + "0" * 64},
        }
        children = {}
        for name, receipt in variants.items():
            child = self.terminal_fail_stage(name=name, foreground=False, **receipt)
            self.assertEqual(DC._cleanup_receipt_reason(child), "", name)
            children[name] = child
        with patch_split(DC, "namespace_gone", return_value="present"):
            result = self.close()
        self.assertEqual(result["state"], "termination-pending")
        for name, child in children.items():
            with self.subTest(name):
                self.assertIn(child["attempt_id"], result["pending_attempts"])
                current = CLOSE._rows(self.jobs)[child["attempt_id"]][1]
                self.assertNotIn("parent_close_settled", current)
                self.assertEqual(current["failure_class"], "fail")

    def test_bad_cleanup_digest_does_not_veto_valid_foreground_receipt(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        child = self.terminal_fail_stage(name="att-bad-cleanup-digest")
        DC.annotate_attempt_row(self.jobs, child["attempt_id"], {
            "cleanup_receipt_digest": "sha256:" + "0" * 64,
        })
        child = CLOSE._rows(self.jobs)[child["attempt_id"]][1]
        self.assertTrue(DC._foreground_reap_receipt(child))
        self.assertEqual(DC._cleanup_receipt_reason(child), "")
        result = self.close()
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(CLOSE._rows(self.jobs)[child["attempt_id"]][1].get(
            "parent_close_settled"), "1")

    def test_start_pin_receipt_closes_owner_preserves_resource_and_starts_current_pin(self):
        import shlex
        import route_authority as AUTH
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                child = ParentCloseTest(); child.setUp()
                try:
                    target = "claude" if harness == "codex" else "codex"
                    child.route = ROUTE.compose_route(
                        capability="autopilot-code", capability_mode="debug", shape="staged",
                        graph="execute,test,report", slug="pin-handoff", cwd=child.base,
                        artifact_root=child.artifacts, spec_read="fixture", unassigned=True,
                        dispatch_evidence=child.route["dispatch_evidence"], parent_harness="codex",
                        work_request={"text": "Fix the bug and verify it", "owner_harness": harness})
                    child.path = child.path.with_name(child.route["route_id"] + ".json")
                    child.path.write_text(json.dumps(child.route))
                    owner = child.process("att-owner")
                    child.row("att-owner", process=owner, harness=harness)
                    failed_stage = child.terminal_fail_stage(name="att-terminal-fail")
                    resource = child.process("att-owner")
                    child.resource(resource)
                    sealed = child.path.read_bytes()
                    # The real CLI records the pin and returns one exact next command.
                    notice = io.StringIO()
                    argv = ["capability-route.py", "start", "--route", str(child.path),
                            "--jobs", str(child.jobs), "--pin", "owner=" + target,
                            "--pin", "worker=" + target]
                    with patch_split(ROUTE, "_pin_change_probe", return_value=([], [])), \
                            mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(notice):
                        ROUTE.main()
                    receipt = json.loads(notice.getvalue())
                    self.assertEqual(receipt.get("reason"), "owner-pin-handoff", receipt)
                    command = shlex.split(receipt["recovery_command"])
                    self.assertIn("close", command)
                    self.assertNotIn("--stop-resources", command)
                    self.assertIsNone(owner.poll())
                    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    closed = json.loads(result.stdout)
                    self.assertEqual(closed["state"], "cancelled", closed)
                    self.assertIn("successor_route", closed, closed)
                    settled = CLOSE._rows(child.jobs)[failed_stage["attempt_id"]][1]
                    self.assertEqual(settled.get("parent_close_settled"), "1")
                    self.assertEqual(settled["failure_class"], "fail")
                    owner.wait(timeout=5)
                    self.assertIsNone(resource.poll())
                    successor_path = Path(closed["successor_route"])
                    successor = ROUTE.verify_route(json.loads(successor_path.read_text()))
                    self.assertEqual(successor["source_route_id"], child.route["route_id"])
                    self.assertEqual(AUTH.sealed_pin_harness(successor, worker_type="owner"), target)
                    self.assertEqual(child.path.read_bytes(), sealed)
                    replay = subprocess.run(command, capture_output=True, text=True, timeout=60)
                    self.assertEqual(replay.returncode, 0, replay.stderr)
                    self.assertEqual(json.loads(replay.stdout)["successor_route"], str(successor_path))
                    with mock.patch.object(ROUTE, "build_continuation_route",
                                           side_effect=AssertionError("replayed close rebuilt its suffix")), \
                            patch_split(work_start, "_route_module", return_value=ROUTE):
                        replayed = work_start.pin_handoff_continuation(
                            child.route, child.path, child.jobs, closed)
                    self.assertEqual(replayed["successor_route"], str(successor_path))
                    # Changing back to the original harness still follows the current pin,
                    # rather than returning the previously prepared target from the journal.
                    for selected in (harness, target):
                        for pin_target in ("owner", "worker"):
                            AUTH.record_pin_change(child.route, target=pin_target,
                                pin={"harness": selected, "model": None, "effort": None},
                                by={"harness": "codex", "session_id": "fixture-parent"},
                                source="fixture", tuples=[], candidates=[])
                        replayed = work_start.pin_handoff_continuation(
                            child.route, child.path, child.jobs, CLOSE.close(child.route, child.path, jobs=child.jobs))
                        replay_route = json.loads(Path(replayed["successor_route"]).read_text())
                        self.assertEqual(AUTH.sealed_pin_harness(replay_route, worker_type="owner"), selected)
                        self.assertIsNone(resource.poll())
                    calls = []
                    def launch(command, **kwargs):
                        calls.append(command)
                        aid = command[command.index("--attempt-id") + 1]
                        meta = {"attempt_id": aid, "parent_sid": "fixture-parent", "launch_started": "1",
                                "worker_type": "owner", "harness": target, "dispatch_depth": "1",
                                "route_id": successor["route_id"], "route_hash": successor["route_hash"],
                                "owner_route_id": successor["route_id"], "owner_route_hash": successor["route_hash"],
                                "owner_route_file": str(successor_path), "parent_completion_delivery": "codex-native-queue"}
                        with child.jobs.open("a") as stream:
                            stream.write("now\topen\t12\tparent\ttask\t" + ",".join(k + "=" + v for k, v in meta.items()) + "\n")
                        return subprocess.CompletedProcess(command, 0, "registered=1 started=1 child_spawned=1\n", "")
                    with mock.patch.object(work_start, "join_selected_attempts", return_value={"state": "timeout", "children": []}), \
                            mock.patch.object(work_start, "parent_next", return_value=("end-turn", "fixture", "")):
                        started = work_start.start_work(successor, successor_path, child.jobs, run=launch)
                        repeated = work_start.start_work(successor, successor_path, child.jobs, run=launch)
                    self.assertTrue(started["owner_started"], started)
                    self.assertTrue(repeated["owner_started"], repeated)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][calls[0].index("--adapter") + 1], target)
                    self.assertIsNone(resource.poll())
                finally:
                    child.doCleanups()

    def test_two_owner_pin_handoffs_keep_the_same_cycle_open_across_harness_rotation(self):
        import artifact_identity
        import artifact_producer as PRODUCER
        import route_authority as AUTH

        rotations = (("codex", "claude", "codex"),
                     ("claude", "opencode", "claude"),
                     ("opencode", "codex", "opencode"))
        for rotation in rotations:
            with self.subTest(rotation=rotation):
                fixture = ParentCloseTest()
                fixture.setUp()
                try:
                    initial = ROUTE.compose_route(
                        capability="autopilot-code", capability_mode="debug", shape="staged",
                        graph="execute,test,report", slug="two-hop-pin-handoff", cwd=fixture.base,
                        artifact_root=fixture.artifacts, spec_read="fixture", unassigned=True,
                        dispatch_evidence=fixture.route["dispatch_evidence"], parent_harness="codex",
                        work_request={"text": "Continue the same task through two owner handoffs",
                                      "owner_harness": rotation[0]})
                    path = ROUTE.canonical_route_path(fixture.artifacts, initial["route_id"])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(initial))
                    fixture.route, fixture.path = initial, path

                    ids = artifact_identity.IdAllocator()
                    PRODUCER.activate(fixture.artifacts, repository_id=ids.allocate("repository"),
                                      artifact_root_id=ids.allocate("artifact_root"),
                                      w7={"campaign_id": ids.allocate("campaign")})
                    cycle_id = None
                    route_bytes = []
                    for ordinal, harness in enumerate(rotation):
                        owner = fixture.process(f"handoff-owner-{ordinal}")
                        metadata = fixture.row(f"handoff-owner-{ordinal}", process=owner, harness=harness,
                                               capability_mode=fixture.route.get("capability_mode", "dev"))
                        begun = PRODUCER.begin(
                            fixture.artifacts, route_file=fixture.path,
                            capability=fixture.route["capability"],
                            intensity=fixture.route["effective_intensity"],
                            jobs=fixture.jobs, owner_attempt_id=metadata["attempt_id"])
                        if cycle_id is None:
                            cycle_id = begun["cycle_id"]
                        self.assertEqual(begun["cycle_id"], cycle_id)
                        route_bytes.append((fixture.path, fixture.path.read_bytes()))
                        if ordinal == len(rotation) - 1:
                            break

                        target = rotation[ordinal + 1]
                        for pin_target in ("owner", "worker"):
                            AUTH.record_pin_change(
                                fixture.route, target=pin_target,
                                pin={"harness": target, "model": None, "effort": None},
                                by={"harness": "codex", "session_id": "fixture-parent"},
                                source="fixture", tuples=[], candidates=[])
                        outcome = CLOSE.close(fixture.route, fixture.path, jobs=fixture.jobs,
                                              summary=work_start.PIN_HANDOFF_SUMMARY)
                        self.assertEqual(outcome["state"], "cancelled", outcome)
                        proof = CLOSE.verified_owner_pin_handoff_close(fixture.route, jobs=fixture.jobs)
                        self.assertIsNotNone(proof, {
                            "intent": CLOSE.intent(fixture.route, fixture.jobs),
                            "result": CLOSE.settled_result(fixture.route,
                                WS.WorkflowLedger(fixture.route["route_id"], fixture.route["route_hash"],
                                                  jobs=fixture.jobs)),
                            "owner": CLOSE._rows(fixture.jobs).get(metadata["attempt_id"]),
                            "pins": AUTH.pin_changes(fixture.route),
                        })
                        record = PRODUCER.read_cycle_record(fixture.artifacts, cycle_id)
                        self.assertEqual(record["state"], "open", record)
                        self.assertFalse((Path(begun["cycle_dir"]) / "manifest.json").exists())
                        if owner.poll() is None:
                            owner.terminate()
                            owner.wait(timeout=5)
                        predecessor = fixture.route
                        prepared = work_start.pin_handoff_continuation(
                            fixture.route, fixture.path, fixture.jobs, outcome)
                        self.assertTrue(prepared.get("successor_route"), prepared)
                        successor_path = Path(prepared["successor_route"])
                        successor = ROUTE.verify_route(json.loads(successor_path.read_text()))
                        self.assertEqual(successor["source_route_id"], fixture.route["route_id"])
                        self.assertEqual(successor["reason"],
                                         f"owner-pin-handoff:{metadata['attempt_id']}:{target}")
                        self.assertEqual(AUTH.sealed_pin_harness(successor, worker_type="owner"), target)
                        prepared_proof = CLOSE.verified_owner_pin_handoff_close(
                            predecessor, jobs=fixture.jobs)
                        self.assertEqual((prepared_proof or {}).get("successor", {}).get("route_id"),
                                         successor["route_id"])
                        pin_path = AUTH.pin_changes_path(predecessor)
                        pin_bytes = pin_path.read_bytes()
                        pin_rows = [json.loads(line) for line in pin_bytes.splitlines()]
                        owner_pin = next(row for row in pin_rows if row.get("target") == "owner")
                        owner_pin["route_hash"] = "sha256:" + "0" * 64
                        pin_path.write_text("\n".join(json.dumps(row, sort_keys=True)
                                                       for row in pin_rows) + "\n")
                        self.assertIsNone(CLOSE.verified_owner_pin_handoff_close(
                            predecessor, jobs=fixture.jobs))
                        pin_path.write_bytes(pin_bytes)
                        successor_bytes = successor_path.read_bytes()
                        tampered_successor = json.loads(successor_bytes)
                        tampered_successor["source_route_hash"] = "sha256:" + "0" * 64
                        successor_path.write_text(json.dumps(tampered_successor))
                        self.assertIsNone(CLOSE.verified_owner_pin_handoff_close(
                            predecessor, jobs=fixture.jobs))
                        successor_path.write_bytes(successor_bytes)
                        fixture.route, fixture.path = successor, successor_path

                    record = PRODUCER.read_cycle_record(fixture.artifacts, cycle_id)
                    self.assertEqual(record["state"], "open", record)
                    self.assertFalse((Path(begun["cycle_dir"]) / "manifest.json").exists())
                    for route_path, original in route_bytes:
                        self.assertEqual(route_path.read_bytes(), original)
                finally:
                    fixture.doCleanups()

    def test_pin_change_recorded_by_the_parent_stays_authority_after_later_handover(self):
        """After a seat handover the effective parent pins; the registered parent is gone."""
        import artifact_identity
        import artifact_producer as PRODUCER
        import route_authority as AUTH

        fixture = ParentCloseTest()
        fixture.setUp()
        try:
            ids = artifact_identity.IdAllocator()
            PRODUCER.activate(fixture.artifacts, repository_id=ids.allocate("repository"),
                              artifact_root_id=ids.allocate("artifact_root"),
                              w7={"campaign_id": ids.allocate("campaign")})
            owner = fixture.process("seat-handover-owner")
            metadata = fixture.row("seat-handover-owner", process=owner, harness="codex",
                                   capability_mode=fixture.route.get("capability_mode", "dev"))
            PRODUCER.begin(fixture.artifacts, route_file=fixture.path,
                           capability=fixture.route["capability"],
                           intensity=fixture.route["effective_intensity"],
                           jobs=fixture.jobs, owner_attempt_id=metadata["attempt_id"])
            self.assertNotEqual(metadata.get("parent_sid"), "seat-successor-parent")
            AUTH.record_pin_change(
                fixture.route, target="owner", pin={"harness": "claude", "model": None, "effort": None},
                by={"harness": "claude", "session_id": "seat-successor-parent"},
                source="fixture", tuples=[], candidates=[])
            outcome = CLOSE.close(fixture.route, fixture.path, jobs=fixture.jobs,
                                  summary=work_start.PIN_HANDOFF_SUMMARY)
            self.assertEqual(outcome["state"], "cancelled", outcome)
            # The writer proved its authority at record time; a later seat
            # handover is not asked to re-authorize the same recorded pin.
            for owns in (True, False):
                with mock.patch.object(AUTH, "owns", return_value=owns):
                    self.assertIsNotNone(CLOSE.verified_owner_pin_handoff_close(
                        fixture.route, jobs=fixture.jobs))
            pin_path = AUTH.pin_changes_path(fixture.route)
            saved = pin_path.read_bytes()
            try:
                rows = [json.loads(line) for line in saved.splitlines() if line.strip()]
                for row in rows:
                    row["at"] = "2999-01-01T00:00:00Z"
                pin_path.write_text("\n".join(json.dumps(row, sort_keys=True)
                                              for row in rows) + "\n")
                self.assertIsNone(CLOSE.verified_owner_pin_handoff_close(
                    fixture.route, jobs=fixture.jobs))
                rows = [json.loads(line) for line in saved.splitlines() if line.strip()]
                for row in rows:
                    if row.get("target") == "owner":
                        row["previous"] = {"harness": "opencode"}
                pin_path.write_text("\n".join(json.dumps(row, sort_keys=True)
                                              for row in rows) + "\n")
                self.assertIsNone(CLOSE.verified_owner_pin_handoff_close(
                    fixture.route, jobs=fixture.jobs))
            finally:
                pin_path.write_bytes(saved)
        finally:
            fixture.doCleanups()

    def test_pin_handoff_holder_identity_transfer_and_two_hops(self):
        """Identity unless a proven handoff preserved the run and resumes its node."""
        import route_authority as AUTH

        fixture = ParentCloseTest()
        fixture.setUp()
        try:
            initial = ROUTE.compose_route(
                capability="autopilot-code", capability_mode="debug", shape="staged",
                graph="execute,test,report", slug="holder-two-hops", cwd=fixture.base,
                artifact_root=fixture.artifacts, spec_read="fixture", unassigned=True,
                dispatch_evidence=fixture.route["dispatch_evidence"], parent_harness="codex",
                work_request={"text": "Hold one preserved run across two handoffs",
                              "owner_harness": "codex"})
            path = ROUTE.canonical_route_path(fixture.artifacts, initial["route_id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(initial))
            fixture.route, fixture.path = initial, path
            node = "execute"
            run_id = "fixture-preserved-run"
            self.assertFalse(CLOSE.pin_handoff_holder(
                str(path), initial["route_id"], initial["route_hash"], node, run_id,
                jobs=fixture.jobs)["inherited"])
            self.assertFalse(CLOSE.pin_handoff_holder(
                str(path), initial["route_id"], "sha256:" + "0" * 64, node, run_id,
                jobs=fixture.jobs)["inherited"])

            prepared = {}
            for ordinal, (launch, target) in enumerate((("codex", "claude"), ("claude", "codex"))):
                owner = fixture.row(f"holder-owner-{ordinal}", harness=launch,
                                    capability_mode="debug")
                if ordinal == 0:
                    fixture.resource(fixture.process("holder-payload"), f"holder-owner-{ordinal}", run_id)
                AUTH.record_pin_change(
                    fixture.route, target="owner",
                    pin={"harness": target, "model": None, "effort": None},
                    by={"harness": target, "session_id": "fixture-parent"},
                    source="fixture", tuples=[], candidates=[])
                outcome = CLOSE.close(fixture.route, fixture.path, jobs=fixture.jobs,
                                      summary=work_start.PIN_HANDOFF_SUMMARY)
                self.assertEqual(outcome["state"], "cancelled", outcome)
                prepared = work_start.pin_handoff_continuation(
                    fixture.route, fixture.path, fixture.jobs, outcome)
                self.assertTrue(prepared.get("successor_route"), prepared)
                holder = CLOSE.pin_handoff_holder(
                    str(path), initial["route_id"], initial["route_hash"],
                    node, run_id, jobs=fixture.jobs)
                self.assertTrue(holder["inherited"], holder)
                self.assertEqual(holder["route_id"], Path(prepared["successor_route"]).stem)
                self.assertEqual(holder["origin"], {
                    "route_file": str(path),
                    "route_id": initial["route_id"],
                    "route_hash": initial["route_hash"]})
                self.assertEqual(len(holder["chain"]), ordinal + 1)
                self.assertFalse(CLOSE.pin_handoff_holder(
                    str(fixture.path), fixture.route["route_id"], fixture.route["route_hash"],
                    "plan", run_id, jobs=fixture.jobs)["inherited"])
                self.assertFalse(CLOSE.pin_handoff_holder(
                    str(fixture.path), fixture.route["route_id"], fixture.route["route_hash"],
                    node, "other-run", jobs=fixture.jobs)["inherited"])
                successor_path = Path(prepared["successor_route"])
                fixture.route = ROUTE.verify_route(json.loads(successor_path.read_text()))
                fixture.route.pop("_registry_current", None)
                fixture.path = successor_path

            final = CLOSE.pin_handoff_holder(
                str(path), initial["route_id"], initial["route_hash"], node, run_id,
                jobs=fixture.jobs)
            self.assertEqual((final["route_id"], final["route_hash"]),
                             (fixture.route["route_id"], fixture.route["route_hash"]))
            self.assertEqual(final["origin"]["route_id"], initial["route_id"])
            self.assertEqual(len(final["chain"]), 2)
            self.assertFalse(CLOSE.pin_handoff_holder(
                str(fixture.path), fixture.route["route_id"], fixture.route["route_hash"],
                node, run_id, jobs=fixture.jobs)["inherited"])
        finally:
            fixture.doCleanups()

    def _lab_stage_pass(self, name, evidence, label, reviewed=True):
        import review_source_subject as SUBJECT

        node = WS.route_node(self.route, name)
        attempt = self.aid("att-" + label)
        metadata = dict(attempt_schema_version=2, dispatch_depth=node["dispatch_depth"],
                        transport="headless", execution_surface="registered-headless",
                        fallback_hop="same-harness-headless", registered_worker="1",
                        attempt_id=attempt, route_id=self.route["route_id"],
                        route_hash=self.route["route_hash"], route_node=name)
        if reviewed and node["kind"] == "review-worker":
            metadata.update(worker_type="review", failure_class="pass")
        process = self.process(label)
        metadata.update(DC.process_launch_identity(process.pid), launch_started="1")
        process.terminate()
        process.wait(timeout=5)
        metadata.update(SUBJECT.seal_attempt(self.jobs, self.route, node, attempt,
                                             attempt_metadata=metadata))
        marker = ROUTE._publish_completion_locked(self.route, node, name, evidence, attempt_id=attempt,
                                                    attempt_metadata=metadata, jobs=self.jobs)
        metadata.update(note="completed-marker", failure_class="pass")
        with self.jobs.open("a") as stream:
            stream.write("\t".join(["2026-12-29T00:00:00Z", "done", str(self.base), str(self.base), attempt,
                                    ",".join(f"{key}={value}" for key, value in metadata.items())]) + "\n")
        return marker

    def _start_lab_resource(self, smoke, exit_code, owner=None, run_id="lab-run"):
        import artifact_producer
        import dispatch_resource_wait as WAIT

        runner = WAIT.supervisor().runner()
        session, live = "original-thread", {}
        if owner:  # a leased owner can settle its own run
            owner = JOIN.exact_attempt_row(self.jobs, owner).metadata
            session, live = "successor-thread", {"owner_pid": owner["pid"], "owner_start": owner["pid_start"]}
        else:
            owner = self.row("original", harness="claude", capability="autopilot-lab", capability_mode="setup")
        release = self.base / "release-payload"
        starts = self.base / "payload-starts"
        log = self.output / ("payload.log" if run_id == "lab-run" else run_id + ".log")
        command = [sys.executable, "-B", "-c",
                   "from pathlib import Path; import sys,time\n"
                   "with Path(sys.argv[1]).open('a') as log: log.write('start\\n')\n"
                   "while not Path(sys.argv[2]).exists(): time.sleep(.01)\n"
                   "raise SystemExit(int(sys.argv[3]))",
                   str(starts), str(release), str(exit_code)]
        registry = self.output / "resource-runs.json"
        saved_owner = owner["attempt_id"]
        body = dict(run_id=run_id, route_id=self.route["route_id"], node="full-run",
                    cwd=str(self.base), command=command, log=str(log),
                    sentinel=str(log.with_suffix(".exit")), artifact_root=str(self.artifacts),
                    parent_attempt_id=saved_owner, status="launching",
                    owner_wait=dict(parent_attempt_id=saved_owner, session_id=session,
                                    route_id=self.route["route_id"], route_hash=self.route["route_hash"],
                                    jobs=str(self.jobs), **live))
        args = SimpleNamespace(jobs=str(self.jobs), run_id=body["run_id"], node="full-run",
                               smoke_attestation=str(smoke), config_manifest=None)
        watch = self.process("existing-watch")
        popen = subprocess.Popen

        def keep_payload(argv, **kwargs):
            child = popen(argv, **kwargs)
            if argv[:2] == ["/bin/bash", "-p"]:
                self.processes.append(child)
            return child

        with mock.patch.object(artifact_producer, "prepare_route_artifact_env",
                               return_value={"AGENT_ARTIFACT_OUTPUT_DIR": str(self.output)}), \
                mock.patch.object(runner.gpu_leases, "resource_admission", return_value=(None, None, {})), \
                mock.patch.object(runner, "start_watch", return_value=(watch, RR.proc_identity(watch.pid))), \
                mock.patch.object(runner.subprocess, "Popen", side_effect=keep_payload), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            runner.start_verified(registry, args, self.route, self.path, body)
        receipt = json.loads(stdout.getvalue().splitlines()[-1])
        self.assertTrue(receipt["payload_spawned"] and receipt["supervisor_alive"])
        payload = next(proc for proc in self.processes if proc.pid == receipt["pid"])
        return registry, body, args, payload, release, starts

    def _pin_lab_owner(self, harness):
        import route_authority as AUTH

        AUTH.record_pin_change(self.route, target="owner",
                               pin={"harness": harness, "model": None, "effort": None},
                               by={"harness": "codex", "session_id": "fixture-parent"},
                               source="fixture", tuples=[], candidates=[])
        close = self.close(summary=work_start.PIN_HANDOFF_SUMMARY)
        handoff = work_start.pin_handoff_continuation(self.route, self.path, self.jobs, close)
        self.assertEqual(work_start.pin_handoff_continuation(
            self.route, self.path, self.jobs, close)["successor_route"], handoff["successor_route"])
        self.path = Path(handoff["successor_route"])
        self.route = json.loads(self.path.read_text())
        return handoff

    def _leased_lab_owner(self, label, harness, sandbox="workspace-write", **extra):
        import dispatch_owner_input as INPUT

        label = "att-" + label
        process = self.process(label)
        lease = DC.supervisor_lease_path(self.jobs, self.aid(label))
        transcript = self.base / "successor-result.jsonl"
        owner = self.row(label, harness=harness, process=process, capability="autopilot-lab",
                         capability_mode="setup", owner_harness=harness,
                         runtime_sandbox=sandbox, supervisor_lease=DC.SUPERVISOR_LEASE_KIND,
                         supervisor_lease_file=str(lease), supervisor_lease_nonce="b" * 64,
                         log_file=str(transcript),
                         completion_delivery=("app-server-supervised" if harness == "codex"
                                              else "session-resume-supervised"), **extra)
        owner_attempt = owner["attempt_id"]
        held = contextlib.ExitStack()
        held.enter_context(DC.hold_supervisor_lease(self.jobs, owner_attempt, lease))
        owner_input = INPUT.OwnerInput(self.jobs, owner_attempt, "successor-thread",
                                       "codex-active-turn" if harness == "codex" else "claude-session-resume",
                                       lambda _: None)
        held.callback(owner_input.close)
        self.release_owner = held.close  # an owner lets go before its route is handed over
        self.addCleanup(held.close)
        return owner_attempt, process, transcript

    def _finish_lab_owner_report(self, report, owner, process, transcript, harness, closed="closed"):
        handoff = f"artifact: {report}\nverdict: PASS\nblocker: none"
        events = ([{"type": "result", "subtype": "success", "is_error": False, "result": handoff}]
                  if harness == "claude" else
                  [{"type": "item.completed", "item": {"type": "agent_message", "text": handoff}},
                   {"type": "turn.completed"}])
        transcript.write_text("".join(json.dumps(event) + "\n" for event in events))
        process.terminate()
        process.wait(timeout=5)
        self.assertEqual(DC.reconcile_attempt_terminal(
            self.jobs, owner, "completed-supervisor", evidence={"failure_class": "pass"}), closed)

    def _smoked_lab_route(self, begin=None, reported=False):
        """A lab route through its passed smoke: origin route, driver, smoke writer, record and marker.

        ``begin`` opens the route's artifact cycle; the stages then write in that cycle's folder.
        ``reported`` completes the smoke with its reviewer's report instead of the record itself."""
        self.jobs = self.jobs.with_name("jobs.log")
        self.jobs.touch()
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        self.route = ROUTE.compose_route(capability="autopilot-lab", capability_mode="setup", shape="staged",
            graph="scaffold,smoke,full-run,run-verify,handoff", slug="preserved-lab-run",
            cwd=self.base, artifact_root=self.artifacts, spec_read="fixture", unassigned=True,
            dispatch_evidence=self.route["dispatch_evidence"], parent_harness="codex",
            work_request={"text": "Verify a synthetic preserved run", "owner_harness": "claude"})
        self.path = ROUTE.canonical_route_path(self.artifacts, self.route["route_id"])
        ROUTE.write_once(self.path, self.route)
        origin = self.route
        if begin:
            self.output = begin()
        source = self.output / "experiment-scaffold" / "driver.py"
        config = self.output / "config" / "config.yaml"
        source.parent.mkdir()
        config.parent.mkdir()
        source.write_text("print('A')\n")
        config.write_text("steps: 1\n")
        evidence = self.output / "scaffold.json"
        evidence.write_text('{"verdict":"PASS"}')
        self._lab_stage_pass("scaffold", evidence, "scaffold")

        def attest(name, flags=("-B",)):
            report = self.output / "reviews" / name
            subprocess.run([sys.executable, "-B", str(HERE.parent / "tools/smoke-attestation.py"),
                            "attest", "--input", str(source.parent), "--input", str(config.parent),
                            "--cwd", str(self.base), "--output", str(report), "--",
                            sys.executable, *flags, str(source)], check=True, capture_output=True)
            return report

        original_smoke = attest("smoke-attestation.json")
        smoke_evidence = original_smoke
        if reported:
            smoke_evidence = original_smoke.with_name("smoke-report.md")
            smoke_evidence.write_text("## Verdict: PASS\n")
        original_marker = self._lab_stage_pass("smoke", smoke_evidence, "original-smoke")
        return origin, source, attest, original_smoke, original_marker

    def _check_lab_handoff(self, case):
        import dispatch_resource_wait as WAIT
        import review_source_subject as SUBJECT
        import route_authority as AUTH
        import worker_bootstrap

        origin, source, attest, original_smoke, original_marker = self._smoked_lab_route()
        exit_code = 7 if case == "failed-exit" else 0
        registry, body, args, payload, release, starts = self._start_lab_resource(original_smoke, exit_code)
        origin_watch = SUP.armed_dir(SUP.ledger_for(origin, self.jobs)) / "full-run.json"
        marker_dir = ROUTE.completion_dir(origin["route_id"], jobs=self.jobs)
        originals = {path: path.read_bytes() for path in (self.path, origin_watch, marker_dir / "smoke.json")}

        unchanged = case == "unchanged"
        if not unchanged:
            source.write_text("print('B')\n")
            if case != "changed":
                smoke = WS.route_node(origin, "smoke")
                attempt = self.aid("att-observed-intermediate-input")
                binding = SUBJECT.seal_attempt(self.jobs, origin, smoke, attempt)
                self.row("att-observed-intermediate-input", parent="original", status="done",
                         route_node="smoke", worker_type="review", failure_class="fail", **binding)
                source.write_text("print('A')\n")
                self.assertEqual(SUBJECT.observe(origin, smoke)["digest"], original_marker["source_subject"]["digest"])
        handoff = self._pin_lab_owner("codex")
        self.assertEqual(self.route["resume_from_node"], "full-run" if unchanged else "smoke")
        reviewed_before_handoff = case == "second-handoff-after-review"
        if reviewed_before_handoff:
            self._lab_stage_pass("smoke", attest("smoke-attestation.r2.json"), "fresh-smoke")
        twice = case in {"second-handoff", "second-handoff-after-review"}
        if twice:
            self.row("middle", harness="codex", capability="autopilot-lab", capability_mode="setup")
            self._pin_lab_owner("claude")
            self.assertEqual(self.route["resume_from_node"], "full-run" if reviewed_before_handoff else "smoke")
        harness = "claude" if twice else "codex"
        owner, owner_process, transcript = self._leased_lab_owner("successor", harness)
        controls = SimpleNamespace(thread_id="successor-thread")
        start = SimpleNamespace(route_file=str(self.path), route_node="run-verify",
            route_id=self.route["route_id"], route_hash=self.route["route_hash"],
            jobs=str(self.jobs), parent_attempt_id=owner, dispatch_depth=2,
            attempt_id=self.aid("att-verify"), parent_slug=owner, parent_harness=harness,
            parent_transport="headless", parent_sandbox="workspace-write", worktree=str(self.base))

        self.assertEqual(handoff["resources"], [{"kind": "resource", "run_id": "lab-run",
                                                 "preserved": True, "state": "working"}])
        found = WAIT.context(start, controls)
        self.assertEqual([(row["run_id"], row["pid"]) for _, row in found[3]], [("lab-run", payload.pid)])
        self.assertIn("already has preserved run(s) lab-run", worker_bootstrap.human_run_step(
            self.route, self.path, WS.route_node(self.route, "full-run"), self.jobs))
        destination_watch = SUP.armed_dir(found[2]) / "full-run.json"
        self.assertFalse(destination_watch.exists())
        if case == "old-epoch":
            armed, recorded = found[3][0]
            self.assertTrue(SUP.inherit_resource_watch(self.route, found[2], armed, WAIT.resource_holder(recorded)))
            self.assertFalse(SUP.recover_resource_watches(self.route, self.jobs))

        def refuse_duplicate(*, controller=False):
            snapshot = registry.read_bytes()
            with self.assertRaisesRegex(ValueError, "resource-route-body-conflict"):
                candidate = dict(body, run_id="accidental-restart", log=str(self.base / "new.log"),
                                 sentinel=str(self.base / "new.exit"), parent_attempt_id=owner)
                candidate["owner_wait"] = dict(candidate["owner_wait"], parent_attempt_id=owner,
                    session_id=controls.thread_id, route_id=self.route["route_id"],
                    route_hash=self.route["route_hash"])
                if controller:
                    candidate["owner_wait"]["launch_scope"] = "codex-owner-controller"
                WAIT.supervisor().runner().start_verified(registry, SimpleNamespace(
                    **{**vars(args), "run_id": candidate["run_id"]}), self.route, self.path, candidate)
            self.assertEqual(registry.read_bytes(), snapshot)

        refuse_duplicate()
        if harness == "codex":
            refuse_duplicate(controller=True)
        if case == "missing-proof":
            snapshot = registry.read_bytes()
            registry.write_text('{"runs":{}}')
            with self.assertRaisesRegex(WAIT.HolderUnobserved, "registry-resource-missing"):
                WAIT.held_watches(self.route, self.jobs, "full-run")
            registry.write_bytes(snapshot)
            saved = origin_watch.read_bytes()
            origin_watch.unlink()
            with self.assertRaisesRegex(WAIT.HolderUnobserved, "preserved-watch-unavailable"):
                WAIT.held_watches(self.route, self.jobs, "full-run")
            origin_watch.write_bytes(saved)

        def admit():
            return AUTH.completion_gate(start, "start", HERE.parent, self.jobs, gate=DC.completion_marker_gate)

        # The payload ends before the successor's smoke completes or imports the watch.
        release.touch()
        self.assertEqual(payload.wait(timeout=5), exit_code)
        self.assertEqual(starts.read_text(), "start\n")
        if not exit_code:
            refuse_duplicate()
        if not unchanged and not reviewed_before_handoff:
            if exit_code:
                self.assertEqual(admit()[0], "resource-owner-stage-admission-blocked")
            flags = ("-I",) if case == "changed-command" else ("-B",)
            refreshed = attest("smoke-attestation.r2.json", flags)
            marker = self._lab_stage_pass("smoke", refreshed, "fresh-smoke")
            self.assertNotEqual(refreshed.read_bytes(), original_smoke.read_bytes())
            self.assertIsNotNone(marker.get("source_subject"))
            self.assertGreater(marker["source_subject"]["epoch"], original_marker["source_subject"]["epoch"])
            if case == "missing-proof":
                original_smoke.rename(original_smoke.with_suffix(".unreadable"))
            if case == "changed":
                self.assertEqual(admit()[0], "resource-owner-stage-admission-blocked")
                source.write_text("print('C')\n")
                rebuilt = ROUTE.build_continuation_route(self.route, resume_from_node="full-run",
                    requested_boundary="full-run", reason="inspect current dependencies",
                    artifact_root=self.artifacts)
                self.assertEqual(rebuilt["resume_from_node"], "smoke")
                self.assertNotIn("smoke", [row["node_id"] for row in rebuilt["reused_nodes"]])

        if case in {"changed", "changed-command", "failed-exit", "missing-proof"}:
            self.assertIsNotNone(admit())
            self.assertFalse(found[2].claims())
            self.assertFalse((ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs) / "full-run.json").exists())
        else:
            self.assertIsNone(admit())
            self.assertIsNone(admit())
            self.assertEqual(destination_watch.read_bytes(), originals[origin_watch])
            self.assertEqual(len(found[2].claim_history()), 1)
            self.assertEqual(found[2].state()["nodes"]["full-run"]["evidence"]["owner_attempt_id"], owner)
            result = self.artifacts / "reviews" / "run-verdict.json"
            result.write_text('{"verdict":"PASS"}')
            verified = self._lab_stage_pass("run-verify", result, "verify")
            terminal = WS.route_node(self.route, "handoff")
            self.assertFalse(ROUTE.owner_terminal_prerequisites(self.route, terminal, self.jobs))
            report = self.artifacts / "setup-handoff.json"
            report.write_text('{"verdict":"PASS"}')
            self._finish_lab_owner_report(report, owner, owner_process, transcript, harness)
            gate = ROUTE.terminal_gate_observation(self.route, jobs=self.jobs, exact_terminal=True)["handoff"]
            self.assertTrue(gate["passed"], gate)
            self.assertEqual((verified["sequence"], gate["attempt_id"], gate["evidence"]),
                             (1, owner, str(report)))
            outcome, created = ROUTE.close_route(self.route, self.path, jobs=self.jobs)
            self.assertTrue(created and outcome["terminal_gate_proven"], outcome)
            self.assertEqual(ROUTE.close_route(self.route, self.path, jobs=self.jobs), (outcome, False))
            if case in {"old-epoch", "second-handoff-after-review"}:
                directory = ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs)
                settled = {path: path.read_bytes() for path in directory.glob("*.json")}
                closed = self.path.with_suffix(".outcome.json").read_bytes()
                source.write_text("print('C')\n")
                self.assertIn("full-run", ROUTE.owner_terminal_prerequisites(self.route, terminal, self.jobs))
                self.assertEqual({path: path.read_bytes() for path in settled}, settled)
                self.assertEqual(ROUTE.close_route(self.route, self.path, jobs=self.jobs), (outcome, False))
                self.assertEqual(self.path.with_suffix(".outcome.json").read_bytes(), closed)
        self.assertEqual(list(json.loads(registry.read_text())["runs"]), ["lab-run"])
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def _start_reviewer(self, owner):
        """The owner's own start command, with a stand-in `claude` that only keeps what it was given."""
        fake, given = self.base / "fakebin" / "claude", self.base / "reviewer-input.txt"
        if not fake.exists():
            fake.parent.mkdir()
            fake.write_text('#!/bin/sh\ncase "$*" in *--version*) echo 2.1.300; exit 0;; esac\n'
                            f'echo run >> {given}.runs\ncat > {given}.part\nmv {given}.part {given}\nexec sleep 60\n')
            fake.chmod(0o755)
        env = dict(os.environ, AGENT_DISPATCH_ATTEMPT_ID=owner, AGENT_DISPATCH_SELF_SLUG=owner,
                   AGENT_ROUTE_FILE=str(self.path), CLAUDE_DISPATCH_EARLY_EXIT_WATCH="0",
                   PATH=str(fake.parent) + os.pathsep + os.environ["PATH"])
        out = subprocess.run([sys.executable, "-B", str(HERE / "stage-dispatch-fallback.py"), "--route", str(self.path),
                              "--node", "run-verify", "--jobs", str(self.jobs), "--start",
                              "--progress-window-seconds", "1", "--watchdog-max-windows", "1"],
                             cwd=self.base, env=env, capture_output=True, text=True, timeout=60)
        deadline = time.monotonic() + 20
        while "child_spawned=1\n" in out.stdout and not given.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        return out.stdout, given

    def _check_start_record_review(self, case):
        """A run ended under its successor, whose inputs changed and whose smoke was not (yet) run again."""
        import dispatch_contract_gates as GATES
        import dispatch_resource_wait as WAIT
        import route_authority as AUTH
        import worker_bootstrap

        origin, source, attest, smoke, _ = self._smoked_lab_route()
        exit_code = 7 if case == "failed-exit" else 0
        registry, _, _, payload, release, starts = self._start_lab_resource(smoke, exit_code)
        marker_dir = ROUTE.completion_dir(origin["route_id"], jobs=self.jobs)
        origin_watch = SUP.armed_dir(SUP.ledger_for(origin, self.jobs)) / "full-run.json"
        originals = {path: path.read_bytes() for path in (self.path, origin_watch, marker_dir / "smoke.json", smoke)}
        prompt_args = lambda node, path=None: SimpleNamespace(  # noqa: E731
            worker_type="review", route_file=str(path or self.path), route_node=node, jobs_path=str(self.jobs),
            artifact_root=str(self.artifacts), worktree=str(self.base), parent_attempt_id=None)
        prompt = lambda node, path=None: worker_bootstrap.assignment_prompt(  # noqa: E731
            prompt_args(node, path), "Judge the recorded run.", os.environ)
        changed_line = "Inputs changed since the inherited run started"
        after = case.startswith("after")  # the change comes once the successor already reuses the smoke
        copied = case in {"source-changed", "second-handoff", "after-handoff", "after-second-handoff"}
        if copied:
            copy = source.parent.parent / "attested" / source.parent.name
            shutil.copytree(source.parent, copy)
        if not after:
            source.write_text("print('B')\n")
        # The route that started the run is an ordinary route: neither its decision nor any wording changes.
        run = json.loads(registry.read_text())["runs"]["lab-run"]
        full_run, holder = WS.route_node(origin, "full-run"), WAIT.resource_holder(run)
        self.assertFalse(holder["inherited"])
        with mock.patch.object(GATES, "_launch_record_problem", side_effect=AssertionError("read for an ordinary run")):
            self.assertTrue(GATES.inherited_resource_prerequisites_current(origin, full_run, run, self.jobs, holder))
            for observed in (True, False):
                self.assertEqual(GATES.inherited_resource_refusal_detail(
                    origin, full_run, run, self.jobs, dict(holder, observed=observed)), "")
            self.assertNotIn(changed_line, prompt("run-verify"))

        self._pin_lab_owner("codex")
        self.assertEqual(self.route["resume_from_node"], "full-run" if after else "smoke")
        if case in {"second-handoff", "after-second-handoff", "middle-smoke"}:
            if case == "middle-smoke":
                self._lab_stage_pass("smoke", attest("smoke-attestation.r2.json"), "middle-smoke")
                source.write_text("print('C')\n")
            self.row("middle", harness="codex", capability="autopilot-lab", capability_mode="setup")
            self._pin_lab_owner("claude")
            self.assertEqual(self.route["resume_from_node"], "full-run" if after else "smoke")
        if after:
            source.write_text("print('B')\n")
        harness = "claude" if case in {"second-handoff", "after-second-handoff", "middle-smoke"} else "codex"
        sandbox = ROUTE.WRAPPER_PARENT_SANDBOXES[harness][0] if harness == "claude" else "workspace-write"
        owner, _, _ = self._leased_lab_owner("successor", harness, sandbox)
        start = SimpleNamespace(route_file=str(self.path), route_node="run-verify",
            route_id=self.route["route_id"], route_hash=self.route["route_hash"],
            jobs=str(self.jobs), parent_attempt_id=owner, dispatch_depth=2,
            attempt_id=self.aid("att-verify"), parent_slug=owner, parent_harness=harness,
            parent_transport="headless", parent_sandbox=sandbox, worktree=str(self.base))
        own_dir = ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs)

        def admit():
            return AUTH.completion_gate(start, "start", HERE.parent, self.jobs, gate=DC.completion_marker_gate)

        def refused(text="resource-owner-prerequisites-unverified:full-run"):
            reason, code, fields = admit()
            self.assertEqual((reason, code, fields["detail"]), ("resource-owner-stage-admission-blocked", 65, text))
            self.assertFalse(SUP.ledger_for(self.route, self.jobs).claims())
            self.assertFalse((own_dir / "full-run.json").exists())
            missing = ROUTE.owner_terminal_prerequisites(self.route, WS.route_node(self.route, "handoff"), self.jobs)
            self.assertTrue({"full-run", "run-verify"} <= set(missing), missing)
            if self.route["resume_from_node"] == "smoke" and case != "other-smoke":
                self.assertEqual(missing["smoke"], "completion-marker-absent"
                                 + text.partition("unverified:full-run")[2])

        if case == "still-running":
            refused()
        release.touch()
        self.assertEqual(payload.wait(timeout=5), exit_code)
        bound = hashlib.sha256(originals[smoke]).hexdigest()
        if case.endswith(("record-changed", "record-missing")):
            if case.endswith("record-missing"):
                smoke.unlink()
                now = "missing"
            else:
                smoke.write_bytes(originals[smoke] + b"\n")
                now = hashlib.sha256(smoke.read_bytes()).hexdigest()
            refused("resource-owner-prerequisites-unverified:full-run: start-bound smoke_attestation "
                    f"{smoke} is not the file this run started with (start {bound}, now {now})")
            smoke.write_bytes(originals[smoke])
        elif case in {"other-smoke", "other-smoke-unreadable", "other-smoke-marker-gone"}:
            self._lab_stage_pass("smoke", attest("smoke-attestation.r2.json"), "fresh-smoke")
            if case == "other-smoke-unreadable":
                (own_dir / "smoke.json").write_text("{")
            elif case == "other-smoke-marker-gone":
                for path in own_dir.glob("smoke*"):
                    path.unlink()
            refused()
        elif case == "smoke-failed":
            # A smoke the successor finished with FAIL is a finished smoke: nothing is taken from the start.
            self.row("att-failed-smoke", parent="att-successor", status="done", route_node="smoke",
                     worker_type="review", failure_class="fail", note=POLICY.REVIEW_BLOCKING_NOTE)
            refused()
        elif case in {"failed-exit", "middle-smoke"}:
            refused()
        else:
            row = lambda: json.loads(registry.read_text())["runs"]["lab-run"]  # noqa: E731
            if harness == "claude":
                receipt, given = self._start_reviewer(owner)
                self.assertIn("child_spawned=1\n", receipt)
                self.assertIn("reason=prior-attempt-still-live\n", self._start_reviewer(owner)[0])
                self.assertEqual(Path(f"{given}.runs").read_text(), "run\n")
            else:
                self.assertIsNone(admit())
            settled = {path: path.read_bytes() for path in own_dir.glob("*.json")}
            if harness != "claude":
                self.assertIsNone(admit())
            ledger = SUP.ledger_for(self.route, self.jobs)
            self.assertEqual(len(ledger.claim_history()), 1)
            self.assertEqual({path: path.read_bytes() for path in own_dir.glob("*.json")}, settled)
            self.assertEqual((row()["status"], row()["exit_code"]), ("succeeded", 0))
            tool = WAIT.supervisor()._load_module("fixture_smoke", "tools/smoke-attestation.py")
            recorded = next(item["sha256"] for item in json.loads(smoke.read_text())["inputs"]
                            if item["path"] == str(source.parent))
            text = prompt("run-verify")
            line = next(line for line in text.splitlines() if line.startswith(changed_line))
            self.assertTrue(line.endswith(
                f"lab-run: `{source.parent}` start sha256 {recorded}, now {tool.digest(source.parent)}, "
                + (f"start-time copy `{copy}`" if copied else "no start-time copy found")), line)
            self.assertNotIn(str(self.artifacts / "config"), line)
            self.assertEqual(text.count(changed_line), 1)
            if harness == "claude":
                self.assertEqual([row for row in given.read_text().splitlines() if changed_line in row], [line])
            self.assertNotIn(changed_line, prompt("handoff"))
            source.write_text("print('A')\n")
            self.assertEqual(prompt("run-verify"), text.replace(line + "\n", ""))
            source.write_text("print('B')\n")
            if case == "source-changed":
                # A smoke finished later with other settings is compared again: the old result stops being current.
                self._lab_stage_pass("smoke", attest("smoke-attestation.r2.json"), "late-smoke")
                self.assertEqual(admit()[0], "resource-owner-stage-admission-blocked")
                self.assertEqual(len(ledger.claim_history()), 1)
            elif harness == "codex":
                # The same reviewer is registered on its own input reading and publishes its verdict once.
                verdict = self.artifacts / "reviews" / "run-verdict.json"
                verdict.write_text('{"verdict":"PASS"}')
                self.assertEqual(self._lab_stage_pass("run-verify", verdict, "verify")["sequence"], 1)
                missing = ROUTE.owner_terminal_prerequisites(
                    self.route, WS.route_node(self.route, "handoff"), self.jobs)
                self.assertEqual(missing, {})
        self.assertEqual(starts.read_text(), "start\n")
        self.assertEqual(list(json.loads(registry.read_text())["runs"]), ["lab-run"])
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def _check_review_order(self, order, command=False):
        """One order of: L the run starts (first, when not named), E it ends, S its owner settles it, C an input
        changes, H the route is handed over, X the start-bound record is lost. The last owner's review then
        opens, is told and publishes once, or is refused by the lost record's name. ``command`` opens it with
        the owner's own start command."""
        import route_authority as AUTH
        import worker_bootstrap

        origin, source, _, smoke, _ = self._smoked_lab_route()
        harness, ordinal = "claude", 0
        sandbox = lambda: ROUTE.WRAPPER_PARENT_SANDBOXES[harness][0] if harness == "claude" else "workspace-write"  # noqa: E731
        owner, process, _ = self._leased_lab_owner("owner-0", harness, sandbox())
        record = smoke.read_bytes()

        def gate():
            start = SimpleNamespace(route_file=str(self.path), route_node="run-verify",
                route_id=self.route["route_id"], route_hash=self.route["route_hash"],
                jobs=str(self.jobs), parent_attempt_id=owner, dispatch_depth=2,
                attempt_id=self.aid("att-verify"), parent_slug=owner, parent_harness=harness,
                parent_transport="headless", parent_sandbox=sandbox(), worktree=str(self.base))
            return AUTH.completion_gate(start, "start", HERE.parent, self.jobs, gate=DC.completion_marker_gate)

        for step in order if "L" in order else "L" + order:
            if step == "L":
                registry, _, _, payload, release, starts = self._start_lab_resource(smoke, 0, owner)
            elif step == "E":
                release.touch()
                self.assertEqual(payload.wait(timeout=5), 0)
            elif step == "S":
                self.assertIsNone(gate())
            elif step == "C":
                source.write_text("print('B')\n")
            elif step == "X":
                smoke.unlink()
            else:
                self.release_owner()
                process.terminate()
                process.wait(timeout=5)
                harness, ordinal = "codex" if harness == "claude" else "claude", ordinal + 1
                self._pin_lab_owner(harness)
                owner, process, _ = self._leased_lab_owner(f"owner-{ordinal}", harness, sandbox())
        verdict = self.artifacts / "reviews" / "run-verdict.json"
        verdict.write_text('{"verdict":"PASS"}')
        told = f"lab-run: `{source.parent}` start sha256 "
        if command:
            receipt, given = self._start_reviewer(owner)
            if "X" in order:
                self.assertIn("child_spawned=0\n", receipt)
                self.assertIn(f"start-bound smoke_attestation {smoke} is not the file this run started with", receipt)
                smoke.write_bytes(record)
            else:
                self.assertIn("child_spawned=1\n", receipt)
                self.assertEqual(given.read_text().count(told), 1)
        elif "X" in order:
            refusal = gate()
            if refusal is None:
                with self.assertRaises(ValueError) as raised:
                    ROUTE.review_lineage_routes(self.route, "run-verify")
                refusal = str(raised.exception)
            self.assertIn(f"start-bound smoke_attestation {smoke} is not the file this run started with", str(refusal))
            smoke.write_bytes(record)
        else:
            self.assertIsNone(gate())
            args = SimpleNamespace(worker_type="review", route_file=str(self.path), route_node="run-verify",
                                   jobs_path=str(self.jobs), artifact_root=str(self.artifacts),
                                   worktree=str(self.base), parent_attempt_id=None)
            text = worker_bootstrap.assignment_prompt(args, "Judge the recorded run.", os.environ)
            self.assertEqual(text.count(told), 1, text)
            self.assertEqual(self._lab_stage_pass("run-verify", verdict, "verify")["sequence"], 1)
            self.assertEqual(ROUTE.owner_terminal_prerequisites(
                self.route, WS.route_node(self.route, "handoff"), self.jobs), {})
        self.assertEqual(starts.read_text(), "start\n")
        self.assertEqual(list(json.loads(registry.read_text())["runs"]), ["lab-run"])
        self.assertEqual(smoke.read_bytes(), record)

    def _check_start_record_close(self, case):
        """The last owner's handoff over a run that stands on its start record, through the runtime's settlement."""
        import artifact_identity
        import artifact_producer as PRODUCER
        import dispatch_terminal_commit as TERMINAL
        import review_source_subject as SUBJECT
        import route_authority as AUTH
        import work_intent

        language = "en" if case == "twice" else "ko"
        os.environ["FLEET_NOW_LANG"] = language
        seat = SimpleNamespace(ordinal=-1)

        def take_seat():
            seat.ordinal += 1
            seat.harness = "codex" if seat.ordinal % 2 else "claude"
            seat.sandbox = ("workspace-write" if seat.harness == "codex"
                            else ROUTE.WRAPPER_PARENT_SANDBOXES[seat.harness][0])
            seat.owner, seat.process, seat.transcript = self._leased_lab_owner(
                f"owner-{seat.ordinal}", seat.harness, seat.sandbox, workflow_completion="runtime-v1")
            return PRODUCER.begin(self.artifacts, route_file=self.path, capability="autopilot-lab",
                                  intensity=self.route["effective_intensity"], jobs=self.jobs,
                                  owner_attempt_id=seat.owner)

        def begin():
            ids = artifact_identity.IdAllocator()
            PRODUCER.activate(self.artifacts, repository_id=ids.allocate("repository"),
                              artifact_root_id=ids.allocate("artifact_root"), w7={"campaign_id": ids.allocate("campaign")})
            return Path(take_seat()["cycle_dir"]) / "artifacts"

        def hand_over():
            self.release_owner()
            seat.process.terminate()
            seat.process.wait(timeout=5)
            self._pin_lab_owner("claude" if seat.harness == "codex" else "codex")
            take_seat()

        def review_gate():
            start = SimpleNamespace(route_file=str(self.path), route_node="run-verify",
                route_id=self.route["route_id"], route_hash=self.route["route_hash"], jobs=str(self.jobs),
                parent_attempt_id=seat.owner, dispatch_depth=2, attempt_id=self.aid("att-verify"),
                parent_slug=seat.owner, parent_harness=seat.harness, parent_transport="headless",
                parent_sandbox=seat.sandbox, worktree=str(self.base))
            return AUTH.completion_gate(start, "start", HERE.parent, self.jobs, gate=DC.completion_marker_gate)

        def missing():
            return ROUTE.owner_terminal_prerequisites(self.route, WS.route_node(self.route, "handoff"), self.jobs)

        origin, source, attest, smoke, completed = self._smoked_lab_route(begin, reported=case == "reported")
        if case == "rewritten":  # the record is written again in its place before the run starts on it
            shutil.copy(smoke, smoke.with_name("smoke-attestation.r1.json"))
            smoke.unlink()
            attest(smoke.name, ("-I",))
        named = completed["evidence"]["sha256"] == hashlib.sha256(smoke.read_bytes()).hexdigest()
        self.assertEqual(named, case not in {"rewritten", "reported"})
        registry, _, _, payload, release, starts = self._start_lab_resource(smoke, 0, seat.owner)
        origin_smoke = ROUTE.completion_dir(origin["route_id"], jobs=self.jobs) / "smoke.json"
        originals = {path: path.read_bytes() for path in (self.path, origin_smoke, smoke)}
        reused = case in {"reused", "unchanged"}
        if not reused:
            source.write_text("print('B')\n")
        hand_over()
        if case == "twice":
            hand_over()
        self.assertEqual(self.route["resume_from_node"], "full-run" if reused else "smoke")
        if case == "reused":
            source.write_text("print('B')\n")
        release.touch()
        self.assertEqual(payload.wait(timeout=5), 0)
        verdict = self.output / "reviews" / "run-verdict.json"
        verdict.write_text('{"verdict":"PASS"}')
        absent = "completion-marker-absent"
        stands = absent + ": the run's start record answers for it once these pass: "
        if not reused:
            self.assertEqual(missing()["smoke"], stands + "full-run, run-verify")
        self.assertIsNone(review_gate())
        own_dir = ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs)
        if case == "twice":
            # A PASS for the same run under the owner before does not judge it for this one.
            self._lab_stage_pass("run-verify", verdict, "earlier-verify")
            self.assertEqual(missing(), {})
            earlier = own_dir
            hand_over()
            self.assertEqual(self.route["resume_from_node"], "smoke")
            own_dir = ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs)
            self.assertIsNone(review_gate())
            copied = [own_dir / path.name for path in earlier.glob("run-verify*")]
            for path in copied:
                path.write_bytes((earlier / path.name).read_bytes())
            found = missing()
            self.assertEqual((set(found), found["smoke"]), ({"smoke", "run-verify"}, stands + "run-verify"))
            for path in copied:
                path.unlink()
        if not reused:
            self.assertEqual(missing(), {"run-verify": absent, "smoke": stands + "run-verify"})
        if case == "handed-over":
            rows = self.jobs.read_bytes()
            self.row("att-failed-verify", parent=f"owner-{seat.ordinal}", status="done", route_node="run-verify",
                     worker_type="review", failure_class="fail", note=POLICY.REVIEW_BLOCKING_NOTE)
            self.assertEqual(missing(), {"run-verify": absent, "smoke": stands + "run-verify"})
            self.jobs.write_bytes(rows)
            self._lab_stage_pass("run-verify", verdict, "own-verify", reviewed=False)
            self.assertEqual(missing(), {"smoke": absent + ": run-verify is not an independent review's PASS"})
        self._lab_stage_pass("run-verify", verdict, "verify")
        self.assertEqual(missing(), {})
        if case == "handed-over":
            bound = hashlib.sha256(originals[smoke]).hexdigest()
            for altered in (None, originals[smoke] + b"\n"):
                now = "missing"
                if altered is None:
                    smoke.unlink()
                else:
                    smoke.write_bytes(altered)
                    now = hashlib.sha256(altered).hexdigest()
                found = missing()
                self.assertIn("full-run", found)
                self.assertEqual(found["smoke"], f"{absent}: start-bound smoke_attestation {smoke} is not the file "
                                                 f"this run started with (start {bound}, now {now})")
                smoke.write_bytes(originals[smoke])
            origin_smoke.unlink()
            self.assertEqual(missing(), {"smoke": absent + ": the smoke the run was started after was never completed"})
            origin_smoke.write_bytes(originals[origin_smoke])
            rows = self.jobs.read_bytes()
            self.row("att-failed-smoke", parent=f"owner-{seat.ordinal}", status="done", route_node="smoke",
                     worker_type="review", failure_class="fail", note=POLICY.REVIEW_BLOCKING_NOTE)
            found = missing()
            self.assertEqual((found["smoke"], "full-run" in found), (absent, True))
            self.jobs.write_bytes(rows)
            self.assertEqual(missing(), {})
        if case == "smoke-again":
            self._lab_stage_pass("smoke", attest("smoke-attestation.r2.json"), "late-smoke")
            found = missing()
            self.assertNotIn("smoke", found)
            self.assertIn("full-run", found)
            return
        report = self.output / "setup-handoff.json"
        report.write_text('{"verdict":"PASS"}')
        if case == "own-marker":
            ROUTE.complete_node(self.route, WS.route_node(self.route, "handoff"), "handoff", report,
                                attempt_id=seat.owner, jobs=self.jobs)
        self.release_owner()
        self._finish_lab_owner_report(report, seat.owner, seat.process, seat.transcript, seat.harness,
                                      closed="already-terminal" if case == "own-marker" else "closed")

        def settle():
            return TERMINAL.settle_owner_completion(
                self.jobs, "done", JOIN.exact_attempt_row(self.jobs, seat.owner).metadata)

        markers = {path: path.read_bytes() for path in own_dir.rglob("*") if path.is_file()}
        first = settle()
        self.assertEqual(first.result, "completed", first)
        slot = TERMINAL.terminal_slot(self.artifacts, self.route["route_id"], seat.owner)
        summary = (slot / work_intent.SUMMARY_NAME).read_text()
        line = {"ko": "앞 실행이 시작할 때 통과한 기록으로 대신한 단계(새로 돌리지 않음): smoke",
                "en": "Stood in for by the record the earlier run passed at its start, not run again: smoke"}[language]
        self.assertEqual(summary.splitlines().count(line), 0 if reused else 1, summary)
        outcome = json.loads(self.path.with_suffix(".outcome.json").read_text())
        self.assertTrue(outcome["terminal_gate_proven"], outcome)
        self.assertEqual(settle().result, "completed")
        self.assertEqual((slot / work_intent.SUMMARY_NAME).read_text(), summary)
        self.assertEqual({path: path.read_bytes() for path in own_dir.rglob("*") if path.is_file()}, markers)
        self.assertFalse(list(own_dir.glob("smoke*")))
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        self.assertEqual(starts.read_text(), "start\n")
        self.assertEqual(list(json.loads(registry.read_text())["runs"]), ["lab-run"])

    def _each_start_record_close(self, *cases):
        for case in cases:
            with self.subTest(case=case):
                fixture = ParentCloseTest()
                fixture.setUp()
                try:
                    fixture._check_start_record_close(case)
                finally:
                    fixture.doCleanups()

    def test_handoff_closes_a_run_reviewed_on_its_start_record(self):
        self._each_start_record_close("handed-over")

    def test_handoff_closes_after_two_handovers(self):
        self._each_start_record_close("twice")

    def test_handoff_the_owner_completed_itself_names_the_start_record_too(self):
        self._each_start_record_close("own-marker")

    def test_reused_smoke_closes_without_the_start_record_line(self):
        self._each_start_record_close("reused", "unchanged")

    def test_handoff_closes_on_the_bytes_the_run_started_with(self):
        # What the smoke's completion names is another file: an earlier writing of the record, or a report.
        self._each_start_record_close("rewritten", "reported")

    def test_handoff_keeps_comparing_a_smoke_the_new_owner_finished(self):
        self._each_start_record_close("smoke-again")

    def test_handed_over_review_of_no_run_is_told_nothing_new(self):
        import worker_bootstrap

        route = {"reason": "owner-pin-handoff:fixture", "nodes": [
            {"id": "review", "kind": "review-worker", "depends_on": ["draft"], "reused_dependencies": [{"node_id": "plan"}]},
            {"id": "draft", "kind": "pipeline-stage"}]}
        self.assertEqual(worker_bootstrap.inherited_run_inputs_prompt(SimpleNamespace(route_node="review"), route), "")

    def test_review_opens_in_every_order_of_end_settlement_change_and_handover(self):
        for order, command in (("ESCH", False), ("ESHC", False), ("EHSHC", False), ("CHESH", False), ("HCHES", False),
                               ("HLHEC", False), ("ESHCX", False), ("EHSCH", True), ("EHSCHX", True)):
            with self.subTest(order=order):
                fixture = ParentCloseTest()
                fixture.setUp()
                try:
                    fixture._check_review_order(order, command)
                finally:
                    fixture.doCleanups()

    def _each_start_record_case(self, *cases):
        for case in cases:
            with self.subTest(case=case):
                fixture = ParentCloseTest()
                fixture.setUp()
                try:
                    fixture._check_start_record_review(case)
                finally:
                    fixture.doCleanups()

    def test_finished_inherited_run_is_reviewed_on_its_start_record(self):
        self._each_start_record_case("source-changed", "no-copy", "second-handoff", "after-handoff",
                                      "after-second-handoff")

    def test_smoke_the_successor_finished_is_still_compared(self):
        self._each_start_record_case("other-smoke", "other-smoke-unreadable", "other-smoke-marker-gone", "middle-smoke",
                                      "smoke-failed")

    def test_unfinished_run_or_altered_start_record_stays_refused(self):
        self._each_start_record_case("still-running", "failed-exit", "record-changed", "record-missing",
                                      "after-handoff-record-changed", "after-handoff-record-missing")

    def test_pin_handoff_after_smoke_recheck_uses_the_existing_payload(self):
        for case in ("unchanged", "changed", "changed-command", "old-epoch", "second-handoff",
                     "second-handoff-after-review", "missing-proof", "failed-exit"):
            with self.subTest(case=case):
                fixture = ParentCloseTest()
                fixture.setUp()
                try:
                    fixture._check_lab_handoff(case)
                finally:
                    fixture.doCleanups()

    def test_owner_pin_handoff_summary_without_recorded_pin_move_is_not_authority(self):
        import artifact_identity
        import artifact_producer as PRODUCER

        fixture = ParentCloseTest()
        fixture.setUp()
        try:
            ids = artifact_identity.IdAllocator()
            PRODUCER.activate(fixture.artifacts, repository_id=ids.allocate("repository"),
                              artifact_root_id=ids.allocate("artifact_root"),
                              w7={"campaign_id": ids.allocate("campaign")})
            process = fixture.process("spoofed-handoff-owner")
            fixture.row("spoofed-handoff-owner", process=process, harness="codex")
            begun = PRODUCER.begin(fixture.artifacts, route_file=fixture.path,
                capability=fixture.route["capability"], intensity=fixture.route["effective_intensity"],
                jobs=fixture.jobs)
            payload = Path(begun["cycle_dir"]) / "artifacts" / "plans" / "handoff-summary-fixture.md"
            payload.parent.mkdir(parents=True, exist_ok=True)
            payload.write_text("ordinary close remains abandoned\n", encoding="utf-8")
            outcome = CLOSE.close(fixture.route, fixture.path, jobs=fixture.jobs,
                                  summary=work_start.PIN_HANDOFF_SUMMARY)
            self.assertEqual(outcome["state"], "cancelled", outcome)
            record = PRODUCER.read_cycle_record(fixture.artifacts, begun["cycle_id"])
            self.assertEqual(PRODUCER._published_cycle_state(fixture.artifacts, record), "abandoned")
            document = json.loads((Path(begun["cycle_dir"]) / "manifest.json").read_text())
            abandoned = next(event for event in document["events"]
                             if event["event_type"] == "cycle.abandoned")
            self.assertEqual(abandoned["payload"]["abandon_reason"], "operator-decision")
            self.assertIsNone(CLOSE.verified_owner_pin_handoff_close(fixture.route, jobs=fixture.jobs))
        finally:
            fixture.doCleanups()

    def _prepare_historical_two_hop_fixture(self):
        import artifact_identity
        import artifact_manifest as MANIFEST
        import artifact_producer as PRODUCER
        import dispatch_terminal_commit as TERMINAL
        import route_authority as AUTH
        import route_identity as ROUTE_IDENTITY
        from dispatch_completion_join import exact_attempt_row

        fixture = ParentCloseTest()
        fixture.setUp()
        try:
            rotation = ("codex", "claude", "codex")
            route = ROUTE.compose_route(
                capability="autopilot-spec", capability_mode="update", shape="staged",
                graph="review,prd-transaction", slug="historical-owner-pin-handoff",
                cwd=fixture.base, artifact_root=fixture.artifacts, spec_read="fixture", unassigned=True,
                dispatch_evidence=fixture.route["dispatch_evidence"], parent_harness="codex",
                work_request={"text": "Complete the same spec cycle after two owner handoffs",
                              "owner_harness": rotation[0]})
            # These sealed digests and release split come from the real target's
            # v3.47.0 route basis and v3.48.0 owner launch. Keep only compact
            # provenance in this hermetic fixture; never depend on an installed
            # release tree at test time.
            old_registry_digest = "sha256:67471577db7a8f65d3c1ae24df920d33031882ae214c938db8d1a628b26bfc2a"
            old_capability_digest = "sha256:bd146b5b0abf97788e9695cf9c70d5f956677d837712688c9fad811035495643"
            # The unit heads now carry a default `field:`, so today's unit digest is no longer the one
            # v3.47.0 sealed; this fixture needs only the unit axis to read current beside a stale registry.
            old_unit_digest = ROUTE.unit_catalog_digest()
            historical_release_root = fixture.base / "sealed-release-v3.47.0"
            historical_release_root.mkdir()
            (historical_release_root / "release-provenance.json").write_text(json.dumps({
                "version": "v3.47.0", "registry_digest": old_registry_digest,
                "capability_registry_digest": old_capability_digest,
                "unit_catalog_digest": old_unit_digest,
                "unit_count": 34,
                "topology_recipe_count": 29,
                "route_schema_version": route["schema_version"],
            }), encoding="utf-8")
            owner_launch_root = fixture.base / "owner-launch-v3.48.0"
            owner_launch_root.mkdir()
            current_registry_digest = ROUTE.TOPO.registry_digest(ROUTE.TOPO.load_registry())
            current_unit_digest = ROUTE.unit_catalog_digest()
            self.assertNotEqual(old_registry_digest, current_registry_digest)
            self.assertEqual(old_unit_digest, current_unit_digest)
            route["validation_basis"] = {
                "basis_version": 1,
                "registry_root": str(historical_release_root),
                "unit_catalog_root": str(historical_release_root),
                "runtime_root": str(historical_release_root),
                "runtime_root_validated": True,
                "runtime_root_match": True,
            }
            route["registry_digest"] = old_registry_digest
            route["capability_registry_digest"] = old_capability_digest
            route["unit_catalog_digest"] = old_unit_digest
            route["route_hash"] = ROUTE_IDENTITY.route_hash(route)
            route["route_id"] = ROUTE_IDENTITY.route_id_from_hash(route["route_hash"])
            route_file = ROUTE.canonical_route_path(fixture.artifacts, route["route_id"])
            route_file.parent.mkdir(parents=True, exist_ok=True)
            route_file.write_text(json.dumps(route))
            fixture.route, fixture.path = route, route_file
            ids = artifact_identity.IdAllocator()
            PRODUCER.activate(fixture.artifacts, repository_id=ids.allocate("repository"),
                              artifact_root_id=ids.allocate("artifact_root"),
                              w7={"campaign_id": ids.allocate("campaign")})

            cycle_id = None
            cycle_dir = None
            outcomes = []
            route_bytes = []
            for ordinal, harness in enumerate(rotation[:2]):
                current_route_bytes = fixture.path.read_bytes()
                process = fixture.process(f"historical-owner-{ordinal}")
                metadata = fixture.row(
                    f"historical-owner-{ordinal}", process=process, harness=harness,
                    capability="autopilot-spec", capability_mode="update", intensity="standard")
                begun = PRODUCER.begin(
                    fixture.artifacts, route_file=fixture.path, capability="autopilot-spec",
                    intensity="standard", jobs=fixture.jobs, owner_attempt_id=metadata["attempt_id"])
                cycle_id = cycle_id or begun["cycle_id"]
                cycle_dir = Path(begun["cycle_dir"])
                self.assertEqual(begun["cycle_id"], cycle_id)
                if ordinal == 1:
                    self.assertEqual(fixture.path.read_bytes(), current_route_bytes,
                                     "owner begin changed the immutable continuation route")
                route_bytes.append((fixture.path, current_route_bytes))
                if ordinal == 0:
                    prd = cycle_dir / "artifacts" / "spec" / "prd.md"
                    prd.parent.mkdir(parents=True, exist_ok=True)
                    prd.write_text("# Historical handoff fixture PRD\n", encoding="utf-8")
                    review = cycle_dir / "artifacts" / "spec" / "_internal" / "reviews" / "verdict.md"
                    review.parent.mkdir(parents=True, exist_ok=True)
                    review.write_text("fixture review passed\n", encoding="utf-8")
                    owner_report = cycle_dir / "artifacts" / "spec" / "_internal" / "owner-report.md"
                    owner_report.parent.mkdir(parents=True, exist_ok=True)
                    owner_report.write_text("fixture terminal report\n", encoding="utf-8")

                target = rotation[ordinal + 1]
                for pin_target in ("owner", "worker"):
                    AUTH.record_pin_change(
                        fixture.route, target=pin_target,
                        pin={"harness": target, "model": None, "effort": None},
                        by={"harness": "codex", "session_id": "fixture-parent"},
                        source="fixture", tuples=[], candidates=[])
                outcome = CLOSE.close(fixture.route, fixture.path, jobs=fixture.jobs,
                                      summary=work_start.PIN_HANDOFF_SUMMARY)
                self.assertEqual(outcome["state"], "cancelled", outcome)
                outcomes.append(outcome)
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                if ordinal == 0:
                    prepared = work_start.pin_handoff_continuation(
                        fixture.route, fixture.path, fixture.jobs, outcome)
                    successor_path = Path(prepared["successor_route"])
                    successor_disk = json.loads(successor_path.read_text())
                    self.assertEqual(AUTH.sealed_pin_harness(successor_disk, worker_type="owner"), target,
                                     successor_disk.get("selection_pins"))
                    fixture.route = ROUTE.verify_route(json.loads(successor_path.read_text()))
                    fixture.route.pop("_registry_current", None)
                    fixture.path = successor_path

            # Reopen the current continuation under its cancelled owner only long enough to
            # retain the same cycle; the second close is the historical preimage boundary.
            final_handoff = outcomes[-1]
            self.assertEqual(PRODUCER.read_cycle_record(fixture.artifacts, cycle_id)["state"], "open")
            live_review_lease_path = PRODUCER._review_lease_path(
                fixture.artifacts, cycle_id, "historical-live-review")
            PRODUCER.review_lease_acquire(
                fixture.artifacts, cycle_id=cycle_id, attempt_id="historical-live-review")
            live_review_lease_bytes = live_review_lease_path.read_bytes()
            PRODUCER.review_lease_release(
                fixture.artifacts, cycle_id=cycle_id, attempt_id="historical-live-review")
            abandoned = PRODUCER.finalize(
                fixture.artifacts, cycle_id=cycle_id, state="abandoned",
                abandon_reason="operator-decision")
            self.assertEqual(abandoned["cycle_state"], "abandoned")
            prior_manifest_path = cycle_dir / "manifest.json"
            prior_manifest_bytes = prior_manifest_path.read_bytes()
            prior_document = json.loads(prior_manifest_bytes)
            from artifact_lifecycle import read_manifest_snapshots
            prior_snapshot_bytes = next(raw for raw, saved in read_manifest_snapshots(
                fixture.artifacts, cycle_id) if saved.get("manifest_revision_id") ==
                prior_document.get("manifest_revision_id"))
            self.assertEqual(prior_document["routes"][0]["route_id"], fixture.route["route_id"])
            self.assertEqual(prior_document["routes"][0]["terminal_marker"], "pending")

            # This is fixture construction for the recorded legacy state: the old close had
            # sealed the second route before publishing its exact third successor.
            # The source routes, outcomes and close journals remain production-generated.
            prepared = work_start.pin_handoff_continuation(
                fixture.route, fixture.path, fixture.jobs, final_handoff)
            final_path = Path(prepared["successor_route"])
            final_route = ROUTE.verify_route(json.loads(final_path.read_text()))
            final_route.pop("_registry_current", None)
            for edge_index, (predecessor_path, _original) in enumerate(route_bytes):
                predecessor = json.loads(predecessor_path.read_text())
                proof = CLOSE.verified_owner_pin_handoff_close(predecessor, jobs=fixture.jobs)
                self.assertIsNotNone(proof, predecessor["route_id"])
                expected_successor = (route_bytes[edge_index + 1][0].stem
                                      if edge_index + 1 < len(route_bytes) else final_route["route_id"])
                self.assertEqual(proof["successor"]["route_id"], expected_successor)
            fixture.route, fixture.path = final_route, final_path
            final_owner_process = fixture.process("historical-final-owner")
            final_owner = fixture.row(
                "historical-final-owner", process=final_owner_process, harness=rotation[2],
                capability="autopilot-spec", capability_mode="update", intensity="standard",
                launch_home=str(owner_launch_root))
            binding = TERMINAL.publish_producer_binding(
                artifact_root=fixture.artifacts, jobs=fixture.jobs, route_file=final_path,
                owner_attempt_id=final_owner["attempt_id"], cycle_id=cycle_id, owner_begin=True)
            self.assertEqual(binding.status, "published")
            route_bytes.append((final_path, final_path.read_bytes()))

            review_node = next(node for node in final_route["nodes"] if node["id"] == "review")
            child = fixture.row(
                "historical-final-review", parent="historical-final-owner", harness="codex",
                route_node=review_node["id"], capability="autopilot-spec", capability_mode="update",
                artifact_root=str(fixture.artifacts), intensity="standard", failure_class="pass",
                launch_outcome="reaped-before-publish")
            ROUTE.complete_node(final_route, review_node, review_node["id"], review,
                                attempt_id=child["attempt_id"], jobs=fixture.jobs)

            native_text = f"artifact: {owner_report}\nverdict: PASS\nblocker: none"
            native_log = fixture.jobs.parent / "historical-owner.jsonl"
            native_rows = {
                "codex": [{"type": "item.completed", "item": {"type": "agent_message", "text": native_text}},
                          {"type": "turn.completed"}],
                "claude": [{"type": "result", "subtype": "success", "is_error": False,
                            "result": native_text}],
                "opencode": [{"type": "text", "sessionID": "ses_fixture",
                              "part": {"type": "text", "text": native_text}},
                             {"type": "step_finish", "sessionID": "ses_fixture",
                              "part": {"type": "step-finish", "reason": "stop"}}],
            }[rotation[2]]
            native_log.write_text("\n".join(json.dumps(row) for row in native_rows) + "\n")
            final_owner_process.terminate()
            final_owner_process.wait(timeout=5)
            lines = fixture.jobs.read_text(encoding="utf-8").splitlines()
            for index, line in enumerate(lines):
                fields = line.split("\t")
                current = DC.parse_registry_metadata(fields[5])
                if current.get("attempt_id") != final_owner["attempt_id"]:
                    continue
                current.update(attempt_schema_version="2", execution_surface="registered-headless",
                    transport="headless", fallback_hop="same-harness-headless", failure_class="pass",
                    note="completed-supervisor", workflow_completion="runtime-v1",
                    launch_outcome="reaped-before-publish", parent_sid="fixture-parent",
                    parent_completion_delivery="codex-managed-gateway", log_file=str(native_log))
                fields[1] = "done"
                fields[5] = ",".join(f"{key}={value}" for key, value in current.items())
                lines[index] = "\t".join(fields)
            fixture.jobs.write_text("\n".join(lines) + "\n", encoding="utf-8")

        except BaseException:
            fixture.doCleanups()
            raise
        return SimpleNamespace(**{key: value for key, value in locals().items() if key != "self"})

    def test_historical_two_hop_handoff_finishes_once_and_reuses_shared_admission(self):
        from dispatch_completion_join import exact_attempt_row
        setup = self._prepare_historical_two_hop_fixture()
        fixture = setup.fixture
        PRODUCER, TERMINAL, MANIFEST = setup.PRODUCER, setup.TERMINAL, setup.MANIFEST
        cycle_id, cycle_dir = setup.cycle_id, setup.cycle_dir
        route_bytes, outcomes = setup.route_bytes, setup.outcomes
        prior_manifest_path, prior_manifest_bytes = setup.prior_manifest_path, setup.prior_manifest_bytes
        prior_document, prior_snapshot_bytes = setup.prior_document, setup.prior_snapshot_bytes
        final_path, final_route, final_owner = setup.final_path, setup.final_route, setup.final_owner
        binding, review, owner_report = setup.binding, setup.review, setup.owner_report
        review_node = setup.review_node
        live_review_lease_path = setup.live_review_lease_path
        live_review_lease_bytes = setup.live_review_lease_bytes
        read_manifest_snapshots = setup.read_manifest_snapshots
        try:
            original_finalize = PRODUCER.finalize
            crash_once = {"remaining": True}
            def interrupt_historical_refresh(root, **kwargs):
                if crash_once["remaining"] and kwargs.get("expected_binding") is not None:
                    crash_once["remaining"] = False
                    kwargs["crash_after_manifest"] = True
                return original_finalize(root, **kwargs)
            with patch_split(PRODUCER, "finalize", side_effect=interrupt_historical_refresh):
                interrupted = TERMINAL.settle_owner_completion(
                    fixture.jobs, "done", exact_attempt_row(fixture.jobs, final_owner["attempt_id"]).metadata)
            self.assertEqual(interrupted.result, "recoverable", interrupted)
            self.assertTrue(PRODUCER.journal_path(fixture.artifacts, cycle_id).exists())

            # Probe the real historical completion context while the exact finish is
            # stopped after manifest publication. These checks use the same abandoned
            # snapshot and immutable terminal binding as the production retry below.
            historical_record = PRODUCER.read_cycle_record(fixture.artifacts, cycle_id)
            exact_binding = TERMINAL.load_producer_binding(
                artifact_root=fixture.artifacts, route_id=final_route["route_id"],
                owner_attempt_id=final_owner["attempt_id"]).binding
            def historical_context(expected=exact_binding):
                return PRODUCER._historical_handoff_completion_context(
                    fixture.artifacts, historical_record, prior_document, expected)

            historical = historical_context()
            self.assertIsNotNone(historical, "baseline historical handoff proof must remain valid")
            completion_binding, _sealed_route, historical_outcome, preserved, _gates = historical
            completed_path = cycle_dir / "manifest.json"
            completed_candidate = json.loads(completed_path.read_text())
            self.assertTrue(PRODUCER._evaluate_provisional_completion(
                fixture.artifacts, historical_record, completed_candidate, completion_binding,
                historical_outcome, preserved=preserved, first_completion=True))

            missing_role = json.loads(json.dumps(completed_candidate))
            missing_role["artifacts"] = []
            missing_role["artifact_revisions"] = []
            self.assertFalse(PRODUCER._evaluate_provisional_completion(
                fixture.artifacts, historical_record, missing_role, completion_binding,
                historical_outcome, preserved=preserved, first_completion=True),
                "first historical completion must retain the required-role check")

            primary_revision = next(
                row for row in completed_candidate["artifact_revisions"]
                if (row.get("locator") or {}).get("path", "").endswith("spec/prd.md"))
            primary_payload = cycle_dir / primary_revision["locator"]["path"]
            primary_bytes = primary_payload.read_bytes()
            try:
                primary_payload.write_bytes(primary_bytes + b" changed during historical finish\n")
                self.assertFalse(PRODUCER._evaluate_provisional_completion(
                    fixture.artifacts, historical_record, completed_candidate, completion_binding,
                    historical_outcome, preserved=preserved, first_completion=True),
                    "first historical completion must verify current payload bytes")
            finally:
                primary_payload.write_bytes(primary_bytes)

            foreign_binding = dict(exact_binding)
            foreign_binding["cycle_id"] = "cyc_" + "f" * 32
            self.assertIsNone(historical_context(foreign_binding),
                              "a foreign cycle binding cannot prove this history")
            foreign_binding = dict(exact_binding)
            foreign_binding["owner_attempt_id"] = fixture.aid("foreign-owner")
            self.assertIsNone(historical_context(foreign_binding),
                              "a foreign owner binding cannot prove this history")

            # A canonical, correctly hashed sibling continuation is a real fork
            # candidate; it must make the abandoned history ineligible.
            import route_identity as ROUTE_IDENTITY
            fork = json.loads(final_path.read_text())
            current_pin = fork["selection_pins"]["owner"]["harness"]
            fork["selection_pins"]["owner"]["harness"] = (
                "opencode" if current_pin != "opencode" else "claude")
            fork["route_hash"] = ROUTE_IDENTITY.route_hash(fork)
            fork["route_id"] = ROUTE_IDENTITY.route_id_from_hash(fork["route_hash"])
            fork_path = ROUTE.canonical_route_path(fixture.artifacts, fork["route_id"])
            self.assertNotEqual(fork_path, final_path)
            fork_path.write_text(json.dumps(fork), encoding="utf-8")
            PRODUCER._ROUTE_EDGES.clear()
            try:
                fork_admission = PRODUCER.cycle_route_admission(
                    fixture.artifacts, historical_record, final_route,
                    finalize=True, validation_only=True)
                self.assertEqual(fork_admission.reason,
                                 "cycle-route-binding-mismatch:lineage-fork")
                self.assertIsNone(historical_context(), "a forked continuation cannot take the cycle")
            finally:
                fork_path.unlink()
                PRODUCER._ROUTE_EDGES.clear()

            # Missing and contradictory parent-close history both reject the
            # same real historical consumer; restore exact journal bytes after each probe.
            predecessor = json.loads(route_bytes[-2][0].read_text())
            close_ledger = WS.WorkflowLedger(
                predecessor["route_id"], predecessor["route_hash"], jobs=fixture.jobs)
            journal_before = close_ledger.journal_path.read_bytes()
            journal_lines = journal_before.decode("utf-8").splitlines(keepends=True)
            missing_result_lines = []
            removed_results = 0
            for line in journal_lines:
                entry = json.loads(line)
                evidence = entry.get("evidence") or {}
                if isinstance(evidence.get("parent_close_result"), dict):
                    removed_results += 1
                else:
                    missing_result_lines.append(line)
            self.assertGreater(removed_results, 0)
            try:
                close_ledger.journal_path.write_text("".join(missing_result_lines), encoding="utf-8")
                self.assertIsNone(historical_context(), "missing close result history must fail closed")
            finally:
                close_ledger.journal_path.write_bytes(journal_before)

            contradictory_lines = []
            changed_results = 0
            for line in journal_lines:
                entry = json.loads(line)
                evidence = entry.get("evidence") or {}
                close_result = evidence.get("parent_close_result")
                if isinstance(close_result, dict):
                    close_result["owner_attempt_id"] = fixture.aid("foreign-owner")
                    changed_results += 1
                    line = json.dumps(entry, ensure_ascii=False) + "\n"
                contradictory_lines.append(line)
            self.assertGreater(changed_results, 0)
            try:
                close_ledger.journal_path.write_text("".join(contradictory_lines), encoding="utf-8")
                self.assertIsNone(historical_context(), "contradictory close result history must fail closed")
            finally:
                close_ledger.journal_path.write_bytes(journal_before)

            # The exact owner and children must be quiescent. Exercise both a
            # live child and an unobservable namespace using real registry rows.
            jobs_before = fixture.jobs.read_bytes()
            live_process = fixture.process("historical-live-child")
            fixture.row(
                "historical-live-child", parent="historical-final-owner", process=live_process,
                route_node=review_node["id"], capability="autopilot-spec", capability_mode="update",
                artifact_root=str(fixture.artifacts), intensity="standard")
            try:
                self.assertIsNone(historical_context(), "a live child blocks historical completion")
            finally:
                if live_process.poll() is None:
                    live_process.terminate()
                    live_process.wait(timeout=5)
                fixture.jobs.write_bytes(jobs_before)

            jobs_before = fixture.jobs.read_bytes()
            unknown_child = fixture.terminal_fail_stage(
                parent="historical-final-owner", name="historical-unknown-child",
                status="running", foreground=False, cleanup=False)
            try:
                # Keep this namespace present but unobservable. A host observer
                # may correctly prove the fabricated namespace extinct otherwise.
                with patch_split(DC, "namespace_gone", return_value="present"):
                    self.assertNotEqual(
                        DC.attempt_process_quiescence(unknown_child, terminal_receipt=True).state,
                        "quiescent")
                    self.assertIsNone(historical_context(), "unknown child execution blocks historical completion")
            finally:
                fixture.jobs.write_bytes(jobs_before)

            live_review_lease_path.write_bytes(live_review_lease_bytes)
            try:
                self.assertIsNone(historical_context(), "a live review lease blocks historical completion")
            finally:
                live_review_lease_path.unlink()
            unknown_lease_path = PRODUCER._review_lease_path(
                fixture.artifacts, cycle_id, "historical-unknown-review")
            unknown_lease_path.write_text("{not-json", encoding="utf-8")
            try:
                self.assertIsNone(historical_context(), "an unreadable review lease blocks historical completion")
            finally:
                unknown_lease_path.unlink()

            first = TERMINAL.settle_owner_completion(
                fixture.jobs, "done", exact_attempt_row(fixture.jobs, final_owner["attempt_id"]).metadata)
            self.assertEqual(first.result, "completed", first)
            self.assertEqual(first.shared_publication["status"], "admitted", first.shared_publication)
            completed_bytes = completed_path.read_bytes()
            completed = json.loads(completed_bytes)
            self.assertEqual(completed["cycle"]["state"], "completed")
            self.assertEqual(completed["routes"][:len(prior_document["routes"])], prior_document["routes"])
            self.assertEqual(completed["events"][:len(prior_document["events"])], prior_document["events"])
            self.assertEqual(completed["routes"][-1]["route_id"], final_route["route_id"])
            self.assertTrue(MANIFEST.validate_update(
                completed, preserved=[prior_document], previous=prior_document).ok)
            self.assertNotEqual(prior_manifest_path.read_bytes(), prior_manifest_bytes)
            self.assertIn(prior_snapshot_bytes, [raw for raw, _saved in
                                                read_manifest_snapshots(fixture.artifacts, cycle_id)])
            for route_path, original in route_bytes:
                self.assertEqual(route_path.read_bytes(), original)
            for outcome in outcomes:
                path = Path(outcome["route_file"]).with_suffix(".outcome.json")
                self.assertEqual(json.loads(path.read_text())["state"], "cancelled")

            terminal_state_path = TERMINAL.terminal_slot(
                fixture.artifacts, final_route["route_id"], final_owner["attempt_id"]) / "terminal-commit.json"
            first_terminal = json.loads(terminal_state_path.read_text())
            first_publication = first.shared_publication
            first_event_count = len(completed["events"])
            retry = TERMINAL.settle_owner_completion(
                fixture.jobs, "done", exact_attempt_row(fixture.jobs, final_owner["attempt_id"]).metadata)
            self.assertEqual(retry.result, "completed", retry)
            self.assertEqual(retry.shared_publication["status"], "admitted", retry.shared_publication)
            for identity_key in ("shared_reference_id", "shared_reference_revision_id", "content_digest"):
                self.assertEqual(retry.shared_publication.get(identity_key),
                                 first_publication.get(identity_key), identity_key)
            self.assertEqual(json.loads(terminal_state_path.read_text())["terminal_commit_id"],
                             first_terminal["terminal_commit_id"])
            self.assertEqual(len(json.loads(completed_path.read_text())["events"]), first_event_count)
            self.assertEqual(completed_path.read_bytes(), completed_bytes)
        finally:
            fixture.doCleanups()
    def _seed_historical_terminal_prefix(self, setup):
        import artifact_admission
        import artifact_lifecycle as LIFECYCLE
        import artifact_producer as PRODUCER

        fixture = setup.fixture
        root = fixture.artifacts
        record = PRODUCER.read_cycle_record(root, setup.cycle_id)
        manifest_path = setup.cycle_dir / "manifest.json"
        raw = manifest_path.read_bytes()
        document = json.loads(raw)
        leaf = PRODUCER._finalize_route(root, record)
        self.assertEqual(leaf["route_id"], setup.final_route["route_id"])
        self.assertTrue(PRODUCER.route_is_closed(root, leaf))
        identity = LIFECYCLE.read_root_identity(root)
        binding, sealed_route = LIFECYCLE.bind_existing_runtime_route(
            root, ROUTE.canonical_route_path(root, leaf["route_id"]),
            expected_root_id=identity.artifact_root_id)
        gates = LIFECYCLE._load_capability_route().terminal_gate_observation(
            sealed_route, jobs=fixture.jobs, exact_terminal=True)
        self.assertTrue(ROUTE.terminal_gate_proven(gates))

        allocator = setup.PRODUCER.artifact_identity.IdAllocator()
        revision_id = allocator.allocate("manifest_revision")
        excluded, excluded_symlinks = [], []
        source_facts = PRODUCER._scan_cycle_facts(
            setup.cycle_dir, excluded=excluded, excluded_symlinks=excluded_symlinks)
        self.assertEqual(sorted(source_facts), sorted(
            (row["locator"]["path"], row["content_digest"], row["byte_size"])
            for row in document["artifact_revisions"]))
        event = {
            "event_id": allocator.allocate("event"),
            "stream_id": allocator.allocate("stream"),
            "stream_sequence": 1,
            "event_type": "route.terminal.recorded",
            "target_id": setup.cycle_id,
            "actor": {"kind": "system", "id": "capability-route"},
            "recorded_at": PRODUCER._rfc3339(time.time()),
            "provenance": {
                "source_manifest_id": document["manifest_id"],
                "source_revision_id": revision_id,
                "producer_route_id": leaf["route_id"],
                "algorithm_version": PRODUCER.ALGORITHM_VERSION,
                "schema_version": 1,
                "source_digest": PRODUCER._digest(PRODUCER._canonical([
                    [rel, digest] for rel, digest, _size in source_facts
                ])),
            },
            "evidence_ids": [],
            "payload": {},
        }
        candidate = json.loads(json.dumps(document))
        candidate["manifest_revision_id"] = revision_id
        candidate["routes"] = list(candidate.get("routes", [])) + [{
            "artifact_root_id": identity.artifact_root_id,
            "route_id": binding.route_id,
            "route_hash": binding.route_hash,
            "terminal_marker": "pending",
            "terminal_evidence_id": event["event_id"],
        }]
        candidate["events"] = list(candidate.get("events", [])) + [event]
        candidate = LIFECYCLE._derive_terminal_evidence(
            candidate, binding, sealed_route, recorded_gates=gates)
        report = setup.MANIFEST.validate_update(
            candidate, preserved=PRODUCER._earlier_documents(root, setup.cycle_id, candidate),
            previous=document)
        self.assertTrue(report.ok, report.violations)

        new_raw = setup.MANIFEST.canonical_bytes(candidate)
        new_digest = setup.MANIFEST.manifest_digest(candidate)
        fd = artifact_admission._acquire_lock(root, artifact_admission.LOCK_TIMEOUT_DEFAULT)
        try:
            latest_record = PRODUCER.read_cycle_record(root, setup.cycle_id)
            index = artifact_admission.load_index(root)
            identity = LIFECYCLE.read_root_identity(root)
            self.assertEqual(latest_record["manifest_digest"], setup.MANIFEST.manifest_digest(document))
            LIFECYCLE.preserve_manifest_snapshot(root, setup.cycle_id, raw)
            PRODUCER._write_journal(
                root, setup.cycle_id, state="refreshing", manifest_digest=new_digest,
                previous_manifest_digest=latest_record["manifest_digest"],
                cycle_path=os.path.relpath(str(setup.cycle_dir), str(root)),
                manifest_revision_id=revision_id)
            LIFECYCLE.preserve_manifest_snapshot(root, setup.cycle_id, new_raw)
            PRODUCER._write_atomic(manifest_path, new_raw)
            PRODUCER._commit_sealed(root, latest_record, candidate, new_digest,
                                    now=time.time(), index=index,
                                    previous_digest=latest_record["manifest_digest"])
        finally:
            artifact_admission._release_lock(root, fd)
        return candidate

    def _replace_historical_fixture_preimage(self, setup, document):
        """Pair fixture-only current/snapshot bytes and advance its normal index/record."""
        import artifact_admission
        import artifact_lifecycle as LIFECYCLE
        import artifact_producer as PRODUCER

        root = setup.fixture.artifacts
        manifest_path = setup.cycle_dir / "manifest.json"
        snapshot_path = LIFECYCLE.manifest_snapshot_path(
            root, setup.cycle_id, document["manifest_revision_id"])
        raw = setup.MANIFEST.canonical_bytes(document)
        snapshot_path.write_bytes(raw)
        PRODUCER._write_atomic(manifest_path, raw)
        fd = artifact_admission._acquire_lock(root, artifact_admission.LOCK_TIMEOUT_DEFAULT)
        try:
            record = PRODUCER.read_cycle_record(root, setup.cycle_id)
            index = artifact_admission.load_index(root)
            digest = setup.MANIFEST.manifest_digest(document)
            PRODUCER._commit_sealed(root, record, document, digest, now=time.time(),
                                    index=index, previous_digest=record["manifest_digest"])
        finally:
            artifact_admission._release_lock(root, fd)
        return PRODUCER.read_cycle_record(root, setup.cycle_id)

    def test_historical_terminal_provenance_digest_is_recomputed_before_finish(self):
        from dispatch_completion_join import exact_attempt_row

        setup = self._prepare_historical_two_hop_fixture()
        fixture = setup.fixture
        PRODUCER, TERMINAL = setup.PRODUCER, setup.TERMINAL
        try:
            owner_row = exact_attempt_row(fixture.jobs, setup.final_owner["attempt_id"])
            request = TERMINAL._completion_request(fixture.jobs, "done", owner_row.metadata)
            interrupted = TERMINAL.settle_terminal_commit(
                request, TERMINAL.TerminalCommitServices(crash_after="close-after"))
            self.assertEqual(interrupted.result, "recoverable", interrupted)
            binding = TERMINAL.load_producer_binding(
                artifact_root=fixture.artifacts, route_id=setup.final_route["route_id"],
                owner_attempt_id=setup.final_owner["attempt_id"]).binding
            preimage = self._seed_historical_terminal_prefix(setup)
            source_facts = PRODUCER._scan_cycle_facts(
                setup.cycle_dir, excluded=[], excluded_symlinks=[])
            valid_digest = PRODUCER._digest(PRODUCER._canonical([
                [rel, digest] for rel, digest, _size in source_facts
            ]))
            terminal = next(event for event in preimage["events"]
                            if event.get("event_type") == "route.terminal.recorded")
            self.assertEqual(terminal["provenance"]["source_digest"], valid_digest)
            self.assertIsNotNone(PRODUCER._historical_handoff_completion_context(
                fixture.artifacts, PRODUCER.read_cycle_record(fixture.artifacts, setup.cycle_id),
                preimage, binding, jobs=fixture.jobs))

            tampered = json.loads(json.dumps(preimage))
            terminal = next(event for event in tampered["events"]
                            if event.get("event_type") == "route.terminal.recorded")
            terminal["provenance"]["source_digest"] = "sha256:" + "f" * 64
            record = self._replace_historical_fixture_preimage(setup, tampered)
            self.assertEqual((record["state"], record["cycle_state"]), ("sealed", "abandoned"))
            tampered_context = PRODUCER._historical_handoff_completion_context(
                fixture.artifacts, record, tampered, binding, jobs=fixture.jobs)

            env = dict(os.environ)
            env["AGENT_DISPATCH_JOBS"] = str(fixture.jobs)
            command = [sys.executable, str(HERE / "dispatch_terminal_commit.py"),
                       "finish", "--jobs", str(fixture.jobs),
                       "--attempt", setup.final_owner["attempt_id"]]
            shared_root = fixture.artifacts / "shared"
            shared_before = sorted(path.relative_to(fixture.artifacts).as_posix()
                                   for path in shared_root.rglob("*")) if shared_root.exists() else []
            result = subprocess.run(command, cwd=HERE.parent, env=env,
                                    capture_output=True, text=True, timeout=120)
            self.assertNotEqual(result.returncode, 0, result.stderr[-2000:])
            self.assertIsNone(tampered_context, "paired manifest/snapshot provenance digest must be recomputed")
            current = json.loads((setup.cycle_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(current["cycle"]["state"], "abandoned")
            self.assertEqual(current, tampered)
            self.assertEqual(len([event for event in current["events"]
                                 if event.get("event_type") == "cycle.completed"]), 0)
            self.assertEqual(PRODUCER.read_cycle_record(fixture.artifacts, setup.cycle_id)["manifest_digest"],
                             setup.MANIFEST.manifest_digest(tampered))
            shared_after = sorted(path.relative_to(fixture.artifacts).as_posix()
                                  for path in shared_root.rglob("*")) if shared_root.exists() else []
            self.assertEqual(shared_after, shared_before)

            cases = (
                ("source_manifest_id", PRODUCER.artifact_identity.IdAllocator().allocate("manifest")),
                ("source_revision_id", PRODUCER.artifact_identity.IdAllocator().allocate("manifest_revision")),
                ("producer_route_id", "rt-" + "f" * 16),
                ("algorithm_version", PRODUCER.ALGORITHM_VERSION + "-other"),
                ("schema_version", 2),
            )
            for field, bad_value in cases:
                candidate = json.loads(json.dumps(tampered))
                saved = next(event for event in candidate["events"]
                             if event.get("event_type") == "route.terminal.recorded")
                saved["provenance"][field] = bad_value
                record = self._replace_historical_fixture_preimage(setup, candidate)
                self.assertIsNone(PRODUCER._historical_handoff_completion_context(
                    fixture.artifacts, record, candidate, binding,
                    jobs=fixture.jobs), field)
        finally:
            fixture.doCleanups()

    def test_historical_terminal_prefix_normal_finish_retry_keeps_explicit_jobs(self):
        from dispatch_completion_join import exact_attempt_row

        for first_ambient, retry_ambient in ((False, True), (True, False)):
            with self.subTest(first_ambient=first_ambient, retry_ambient=retry_ambient):
                setup = self._prepare_historical_two_hop_fixture()
                fixture = setup.fixture
                PRODUCER, TERMINAL = setup.PRODUCER, setup.TERMINAL
                try:
                    owner_row = exact_attempt_row(fixture.jobs, setup.final_owner["attempt_id"])
                    request = TERMINAL._completion_request(fixture.jobs, "done", owner_row.metadata)
                    interrupted = TERMINAL.settle_terminal_commit(
                        request, TERMINAL.TerminalCommitServices(crash_after="close-after"))
                    self.assertEqual(interrupted.result, "recoverable", interrupted)
                    terminal_path = TERMINAL._commit_state_path(request)
                    terminal_before = json.loads(terminal_path.read_text(encoding="utf-8"))
                    self.assertEqual(terminal_before["state"], "route-closed")

                    # Assemble the recorded B preimage from the exact closed route
                    # and outcome, then publish it with the common snapshot/index writer.
                    expected_binding = TERMINAL.load_producer_binding(
                        artifact_root=fixture.artifacts, route_id=setup.final_route["route_id"],
                        owner_attempt_id=setup.final_owner["attempt_id"]).binding
                    binding_path = TERMINAL.producer_binding_path(
                        fixture.artifacts, setup.final_route["route_id"], setup.final_owner["attempt_id"])
                    binding_bytes_before = binding_path.read_bytes()
                    self.assertEqual(expected_binding["route_id"], setup.final_route["route_id"])
                    self.assertEqual(expected_binding["cycle_id"], setup.cycle_id)
                    self.assertTrue(PRODUCER._binding_route_unrecorded(
                        setup.cycle_dir / "manifest.json", expected_binding))
                    preimage = self._seed_historical_terminal_prefix(setup)
                    record = PRODUCER.read_cycle_record(fixture.artifacts, setup.cycle_id)
                    self.assertEqual((record["state"], record["cycle_state"]), ("sealed", "abandoned"))
                    manifest_path = setup.cycle_dir / "manifest.json"
                    preimage_bytes = manifest_path.read_bytes()
                    self.assertEqual(preimage["cycle"]["state"], "abandoned")
                    self.assertEqual(len(preimage["routes"]), 2)
                    self.assertEqual(preimage["routes"][0], setup.prior_document["routes"][0])
                    leaf = preimage["routes"][-1]
                    self.assertEqual(leaf["route_id"], setup.final_route["route_id"])
                    self.assertTrue(leaf["terminal_evidence_id"])
                    terminal_events = [event for event in preimage["events"]
                                       if event.get("event_type") == "route.terminal.recorded"]
                    self.assertEqual(len(terminal_events), 1)
                    self.assertEqual(leaf["terminal_evidence_id"], terminal_events[0]["event_id"])
                    self.assertEqual(preimage["events"][:-1], setup.prior_document["events"])
                    self.assertEqual(terminal_events[0]["payload"]["route_id"], setup.final_route["route_id"])
                    self.assertEqual(terminal_events[0]["payload"]["route_hash"], setup.final_route["route_hash"])
                    preimage_snapshot_count = len(
                        setup.read_manifest_snapshots(fixture.artifacts, setup.cycle_id))
                    basis = setup.final_route["validation_basis"]
                    self.assertEqual(Path(basis["runtime_root"]), setup.historical_release_root)
                    self.assertNotEqual(Path(basis["runtime_root"]), HERE.parent.resolve())
                    self.assertEqual(Path(owner_row.metadata["launch_home"]), setup.owner_launch_root)
                    self.assertEqual(owner_row.metadata["owner_route_id"], setup.final_route["route_id"])
                    self.assertEqual(owner_row.metadata["owner_route_hash"], setup.final_route["route_hash"])
                    self.assertIsNotNone(PRODUCER._historical_handoff_completion_context(
                        fixture.artifacts, record, setup.prior_document, expected_binding,
                        jobs=fixture.jobs), "A context must accept the same explicit registry")
                    source_facts = PRODUCER._scan_cycle_facts(
                        setup.cycle_dir, excluded=[], excluded_symlinks=[])
                    historical = PRODUCER._historical_handoff_completion_context(
                        fixture.artifacts, record, preimage, expected_binding, jobs=fixture.jobs)
                    self.assertIsNotNone(historical, "B preimage must pass the full historical verifier")
                    projection = PRODUCER._provisional_completion_projection(
                        fixture.artifacts, record, preimage,
                        source_facts,
                        revision_id=PRODUCER.artifact_identity.IdAllocator().allocate("manifest_revision"),
                        allocator=PRODUCER.artifact_identity.IdAllocator(), now=time.time(),
                        expected_binding=expected_binding, previous_document=preimage, jobs=fixture.jobs)
                    self.assertIsNotNone(projection, "B first-completion projection must preserve the leaf prefix")

                    ambient_jobs = fixture.base / "ambient-dispatch" / "jobs.log"
                    ambient_jobs.parent.mkdir()
                    ambient_jobs.write_bytes(b"")
                    ambient_bytes = ambient_jobs.read_bytes()

                    def run_finish(use_ambient):
                        env = dict(os.environ)
                        if use_ambient:
                            env["AGENT_DISPATCH_JOBS"] = str(ambient_jobs)
                        else:
                            env.pop("AGENT_DISPATCH_JOBS", None)
                        command = [sys.executable, str(HERE / "dispatch_terminal_commit.py"),
                                   "finish", "--jobs", str(fixture.jobs),
                                   "--attempt", setup.final_owner["attempt_id"]]
                        result = subprocess.run(command, cwd=HERE.parent, env=env,
                                                capture_output=True, text=True, timeout=120)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        return json.loads(result.stdout.strip().splitlines()[-1])

                    first = run_finish(first_ambient)
                    self.assertEqual(first["result"], "completed", first)
                    self.assertEqual(first["shared_publication"]["status"], "admitted", first)
                    completed_bytes = manifest_path.read_bytes()
                    completed = json.loads(completed_bytes)
                    self.assertEqual(completed["cycle"]["state"], "completed")
                    self.assertEqual(completed["routes"], preimage["routes"])
                    self.assertEqual(completed["events"][:len(preimage["events"])], preimage["events"])
                    self.assertEqual(completed["events"][len(preimage["events"]):],
                                     [event for event in completed["events"][len(preimage["events"]):]
                                      if event.get("event_type") == "cycle.completed"])
                    self.assertEqual(len(completed["events"]) - len(preimage["events"]), 1)
                    self.assertEqual(len([event for event in completed["events"]
                                         if event.get("event_type") == "route.terminal.recorded"]), 1)
                    self.assertEqual(len(completed["artifact_revisions"]), len(preimage["artifact_revisions"]))
                    self.assertEqual(len(setup.read_manifest_snapshots(fixture.artifacts, setup.cycle_id)),
                                     preimage_snapshot_count + 1)
                    self.assertTrue(setup.MANIFEST.validate_update(
                        completed, preserved=[preimage], previous=preimage).ok)
                    completion_binding, _sealed_route, historical_outcome, preserved, _gates = historical
                    self.assertTrue(PRODUCER._evaluate_provisional_completion(
                        fixture.artifacts, record, completed, completion_binding, historical_outcome,
                        preserved=preserved, first_completion=True))

                    changed_prefix = json.loads(completed_bytes)
                    changed_prefix["routes"][0]["terminal_marker"] = "sha256:" + "f" * 64
                    self.assertFalse(setup.MANIFEST.validate_update(
                        changed_prefix, preserved=[preimage], previous=preimage).ok)
                    changed_event = json.loads(completed_bytes)
                    terminal_event_index = next(
                        index for index, event in enumerate(changed_event["events"])
                        if event.get("event_type") == "route.terminal.recorded")
                    changed_event["events"][terminal_event_index]["payload"]["route_hash"] = "sha256:" + "e" * 64
                    self.assertFalse(setup.MANIFEST.validate_update(
                        changed_event, preserved=[preimage], previous=preimage).ok)
                    duplicate_event = json.loads(completed_bytes)
                    terminal_copy = dict(terminal_events[0])
                    terminal_copy["event_id"] = "evt_" + "f" * 32
                    duplicate_event["events"].append(terminal_copy)
                    self.assertFalse(setup.MANIFEST.validate_update(
                        duplicate_event, preserved=[preimage], previous=preimage).ok)

                    missing_role = json.loads(completed_bytes)
                    missing_role["artifacts"] = []
                    missing_role["artifact_revisions"] = []
                    self.assertFalse(PRODUCER._evaluate_provisional_completion(
                        fixture.artifacts, record, missing_role, completion_binding, historical_outcome,
                        preserved=preserved, first_completion=True))
                    primary_revision = next(
                        row for row in completed["artifact_revisions"]
                        if row["locator"]["path"].endswith("spec/prd.md"))
                    primary_payload = setup.cycle_dir / primary_revision["locator"]["path"]
                    primary_bytes = primary_payload.read_bytes()
                    try:
                        primary_payload.write_bytes(primary_bytes + b" changed during historical finish\n")
                        self.assertFalse(PRODUCER._evaluate_provisional_completion(
                            fixture.artifacts, record, completed, completion_binding, historical_outcome,
                            preserved=preserved, first_completion=True))
                    finally:
                        primary_payload.write_bytes(primary_bytes)
                    self.assertEqual(ambient_jobs.read_bytes(), ambient_bytes)

                    terminal_after = json.loads(terminal_path.read_text(encoding="utf-8"))
                    binding_bytes = binding_path.read_bytes()
                    self.assertEqual(binding_bytes, binding_bytes_before)
                    self.assertEqual(terminal_after["terminal_commit_id"],
                                     terminal_before["terminal_commit_id"])
                    publication = first["shared_publication"]
                    shared_revisions_path = (fixture.artifacts / "shared" / "spec" /
                                             publication["shared_reference_id"] / "revisions")
                    shared_revisions = sorted(path.name for path in shared_revisions_path.iterdir())
                    self.assertEqual(len(shared_revisions), 1)
                    snapshot_count = len(setup.read_manifest_snapshots(fixture.artifacts, setup.cycle_id))
                    first_event_count = len(completed["events"])

                    retry = run_finish(retry_ambient)
                    self.assertEqual(retry["result"], "completed", retry)
                    for key in ("shared_reference_id", "shared_reference_revision_id", "content_digest"):
                        self.assertEqual(retry["shared_publication"].get(key), publication.get(key), key)
                    self.assertEqual(json.loads(terminal_path.read_text(encoding="utf-8"))["terminal_commit_id"],
                                     terminal_after["terminal_commit_id"])
                    self.assertEqual(binding_path.read_bytes(), binding_bytes)
                    self.assertEqual(manifest_path.read_bytes(), completed_bytes)
                    self.assertEqual(len(json.loads(manifest_path.read_text())["events"]), first_event_count)
                    self.assertEqual(len(setup.read_manifest_snapshots(fixture.artifacts, setup.cycle_id)),
                                     snapshot_count)
                    self.assertEqual(sorted(path.name for path in shared_revisions_path.iterdir()), shared_revisions)
                    self.assertEqual(ambient_jobs.read_bytes(), ambient_bytes)
                finally:
                    fixture.doCleanups()

    def test_attached_then_advanced_owner_and_old_children_close_current_binding(self):
        import owner_route_binding as OWNER
        owner = self.process("att-owner")
        self.row("att-owner", process=owner, owner_route_file="", owner_route_id="", owner_route_hash="")
        self.route.update(advance_generation=0, owner_attempt_id=self.aid("att-owner"),
                          route_family_key="fixture-family")
        self.path.write_text(json.dumps(self.route))
        env = {"AGENT_DISPATCH_ATTEMPT_ID": self.aid("att-owner"),
               "AGENT_DISPATCH_WORKER_TYPE": "owner", "AGENT_DISPATCH_DEPTH": "1",
               "AGENT_DISPATCH_ATTEMPT_SCHEMA_VERSION": "2",
               "AGENT_DISPATCH_EXECUTION_SURFACE": "registered-headless",
               "AGENT_DISPATCH_REGISTERED_WORKER": "1", "AGENT_DISPATCH_OWNER_HARNESS": "codex",
               "AGENT_DISPATCH_PARENT_SESSION_ID": "fixture-parent", "AGENT_DISPATCH_JOBS": str(self.jobs)}
        with patch_split(OWNER.ROUTE, "verify_route", side_effect=lambda raw, *a, **k: raw):
            OWNER.publish_owner_route_attachment_from_environment(self.jobs,
                target_route={**self.route, "route_file": str(self.path)}, environ=env)
            old = self.route.copy()
            old_child = self.process("att-old")
            self.row("att-old", parent="att-owner", process=old_child)
            advanced = {**old, "route_id": old["route_id"] + "-next", "route_hash": "sha256:next",
                "advance_generation": 1, "source_route_id": old["route_id"],
                "source_route_hash": old["route_hash"], "source_route_supersession": {
                    "from_route_id": old["route_id"], "from_route_hash": old["route_hash"]}}
            next_path = self.path.with_name(advanced["route_id"] + ".json")
            next_path.write_text(json.dumps(advanced))
            OWNER.publish_owner_route_advance_from_environment(self.jobs,
                source_route={**old, "route_file": str(self.path)},
                target_route={**advanced, "route_file": str(next_path)}, environ=env)
            self.route, self.path = advanced, next_path
            self.row("att-new", parent="att-owner", process=self.process("att-new"),
                route_file=str(next_path), route_node=self.route["nodes"][0]["id"],
                unit="dev/backend", capability="autopilot-code", capability_mode="dev",
                artifact_root=str(self.artifacts), intensity="standard")
            original = self.jobs.read_text()
            value = CLOSE.request(self.route, self.path, jobs=self.jobs)
            self.jobs.write_text(original)  # Interrupted before row annotations.
            old_meta = CLOSE._rows(self.jobs)[self.aid("att-old")][1]
            self.assertTrue(CLOSE.row_requested(old_meta, self.jobs))
            self.assertEqual(CLOSE.recover_attempt(self.jobs, old_meta)["state"], "cancelled")
            self.assertIn(self.aid("att-old"), value["attempts"])
            replay = work_start.start_work(old, Path(old_meta.get("route_file") or self.path), self.jobs)
            self.assertEqual(replay["state"], "cancelled")
            self.assertNotIn("resume_command", replay)
        self.assertIsNotNone(owner.poll())
        self.assertIsNotNone(old_child.poll())

    def test_current_close_ignores_unrelated_incomplete_history_and_route_free_owner(self):
        self.row("att-owner")
        for parent in ("fixture-parent", "foreign-parent"):
            self.row("att-history-" + parent, status="done", parent_sid=parent,
                     owner_route_file=str(self.base / "removed-old-route.json"),
                     owner_route_id="", owner_route_hash="")
        self.row("att-route-free", owner_route_file="", owner_route_id="", owner_route_hash="")
        result = self.close()
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["owner_attempt_id"], self.aid("att-owner"))
        self.assertEqual(CLOSE._rows(self.jobs)[self.aid("att-route-free")][0][1], "open")

    def test_row_requested_uses_indexed_owner_ancestry_on_unrelated_history(self):
        import owner_route_binding as OWNER
        import dispatch_registry_cache as CACHE

        owner_process = self.process("att-owner")
        self.row("att-owner", process=owner_process)
        child_process = self.process("att-child")
        child = self.row("att-child", parent="att-owner", process=child_process)
        with self.jobs.open("a", encoding="utf-8") as handle:
            for index in range(4000):
                handle.write(
                    f"now\tdone\t{self.base}\t{self.base}\told-{index}\t"
                    f"attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    f"attempt_id=att-unrelated-{index:05d},parent_attempt_id=att-foreign,"
                    "worker_type=stage,note=history\n")
        CACHE.clear_cache()
        CACHE.reset_metrics()
        with mock.patch.object(OWNER, "_registry_snapshot",
                               side_effect=AssertionError("full registry snapshot")), \
             patch_split(DC, "parse_registry_metadata",
                               side_effect=AssertionError("full metadata reparse")):
            self.assertFalse(CLOSE.row_requested(child, self.jobs))
        metrics = CACHE.metrics_snapshot()
        self.assertEqual(metrics["content_reads"], 1)
        self.assertEqual(metrics["full_metadata_parses"], 1)

    def test_current_incomplete_binding_still_refuses_without_intent(self):
        self.row("att-owner", owner_route_id="", owner_route_hash="")
        with self.assertRaisesRegex(ValueError, "current-owner-unobservable.*binding-incomplete"):
            self.close()
        self.assertIsNone(CLOSE.intent(self.route, self.jobs))

    def test_same_group_foreign_resource_and_watcher_survive_both_choices(self):
        for stop in (False, True):
            child = ParentCloseTest(); child.setUp()
            try:
                pidfile = child.base / "branches.json"
                script = ("import os,time,json; ps=[]\n"
                    "for i in range(3):\n"
                    " p=os.fork()\n"
                    " if not p: time.sleep(300); os._exit(0)\n"
                    " ps.append(p)\n"
                    "open(" + repr(str(pidfile)) + ",'w').write(json.dumps(ps))\n"
                    "print('ready',flush=True); time.sleep(300)")
                owner = child.process("att-owner", script=script)
                child.row("att-owner", process=owner)
                target, foreign, watcher = json.loads(pidfile.read_text())
                registry, _ = child.resource(SimpleNamespace(pid=target))
                data = json.loads(registry.read_text())
                data["runs"]["foreign"] = {**RR.proc_identity(foreign), "run_id": "foreign",
                    "process_group": owner.pid, "parent_attempt_id": "att-other", "route": "/other/route",
                    "supervision": RR.proc_identity(watcher), "status": "running"}
                registry.write_text(json.dumps(data))
                result = child.close(stop_resources=stop)
                self.assertEqual(result["state"], "cancelled")
                self.assertEqual(DC.process_observation(target)[0] == "present" and
                    DC.process_observation(target)[2] != "Z", not stop)
                for pid in (foreign, watcher):
                    self.assertEqual(DC.process_observation(pid)[0], "present")
                    self.assertNotEqual(DC.process_observation(pid)[2], "Z")
            finally:
                child.doCleanups()

    def test_wrong_resource_namespace_remains_pending_without_local_pid_signals(self):
        owner = self.process("att-owner"); self.row("att-owner", process=owner)
        resource = self.process("att-owner")
        registry, run = self.resource(resource)
        run["pid_namespace"] = "pid:[foreign-namespace]"
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
        result = self.close(stop_resources=True)
        self.assertEqual(result["state"], "termination-pending")
        self.assertEqual(result["resources"][0]["state"], "termination-pending")
        self.assertIsNone(resource.poll())
        self.assertIsNotNone(owner.poll())
        self.assertNotIn((resource.pid, run["starttime"]), CLOSE._protected([
            {"kind": "resource", "row": run}]))
        run["pid_namespace"] = os.readlink("/proc/self/ns/pid")
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
        self.assertEqual(self.close()["state"], "cancelled")
        self.assertIsNotNone(resource.poll())

    def test_terminal_reaper_preserves_resource_with_unknown_namespace(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner, status="done")
        resource = self.process("att-owner")
        registry, run = self.resource(resource)
        run["pid_namespace"] = "pid:[foreign-namespace]"
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
        owner.terminate(); owner.wait(timeout=2)
        fields, meta = CLOSE._rows(self.jobs)[self.aid("att-owner")]
        resources = CLOSE.known_resources(self.route, self.path, self.jobs, {self.aid("att-owner")})
        self.assertEqual(CLOSE._agent_processes(meta, resources), ([], False))
        CLOSE.reap_terminal_descendants(self.jobs, fields)
        self.assertIsNone(resource.poll())
        cleanup = DC.resolve_attempt_cleanup(self.jobs, self.aid("att-owner"), apply=True)
        self.assertFalse(cleanup["settled"])
        self.assertIsNone(resource.poll())

    def test_terminal_reaper_refreshes_resource_branches_during_grace(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner, status="done")
        leftover = self.process("att-owner", ignore_term=True)
        gate, pidfile = self.base / "fork-now", self.base / "payload.pid"
        script = ("import os,subprocess,time\n"
            "print('ready',flush=True)\n"
            f"while not os.path.exists({str(gate)!r}): time.sleep(0.005)\n"
            "child=subprocess.Popen(['sleep','300'],start_new_session=True)\n"
            f"open({str(pidfile)!r},'w').write(str(child.pid))\n"
            "time.sleep(300)\n")
        resource = self.process("att-owner", script=script)
        self.resource(resource)
        owner.terminate(); owner.wait(timeout=2)
        fields, _ = CLOSE._rows(self.jobs)[self.aid("att-owner")]
        original = CLOSE._protected_records
        payload = None

        def publish_branch_after_first_scan(resources):
            nonlocal payload
            protected = original(resources)
            if payload is None:
                gate.touch()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if pidfile.exists() and pidfile.read_text().isdigit():
                        payload = int(pidfile.read_text())
                        break
                    time.sleep(0.005)
                self.assertIsNotNone(payload)
                birth = DC.process_start_ticks(payload)
                self.addCleanup(CLOSE._signal, payload, birth, signal.SIGKILL)
            return protected

        with mock.patch.object(CLOSE, "_protected_records", side_effect=publish_branch_after_first_scan):
            CLOSE.reap_terminal_descendants(self.jobs, fields)
        observation = DC.process_observation(payload)
        self.assertEqual(observation[0], "present")
        self.assertNotEqual(observation[2], "Z")
        self.assertIsNone(resource.poll())
        self.assertIsNotNone(leftover.poll())

    def test_escaped_payload_is_durable_after_root_exit_and_observer_restart(self):
        owner = self.process("att-owner"); self.row("att-owner", process=owner)
        pidfile = self.base / "escaped.pid"
        script = ("import os,time,signal; p=os.fork()\n"
            "if not p:\n os.setsid(); signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(300); os._exit(0)\n"
            "open(" + repr(str(pidfile)) + ",'w').write(str(p)); print('ready',flush=True); time.sleep(300)")
        resource = self.process("att-owner", script=script)
        registry, run = self.resource(resource)
        payload = int(pidfile.read_text())
        value = CLOSE.request(self.route, self.path, jobs=self.jobs, stop_resources=True)
        self.assertIn(payload, {p for p, _ in value["resource_branches"]["fixture-run"]})
        resource.terminate(); resource.wait(timeout=2)
        registry.unlink()  # The durable intent survives deleted runtime sidecar.
        self.assertEqual(CLOSE.recover_attempt(self.jobs,
            CLOSE._rows(self.jobs)[self.aid("att-owner")][1])["state"], "cancelled")
        self.assertIn(DC.process_observation(payload)[2], (None, "", "Z"))

    def test_payload_born_during_term_grace_is_captured_by_exact_resource_tag(self):
        owner = self.process("att-owner"); self.row("att-owner", process=owner)
        pidfile = self.base / "new-payload.pid"
        script = ("import os,time,signal\n"
            "def term(s,f):\n signal.signal(signal.SIGTERM,signal.SIG_IGN); p=os.fork()\n"
            " if not p: os.setsid(); time.sleep(300); os._exit(0)\n"
            " open(" + repr(str(pidfile)) + ",'w').write(str(p))\n"
            "signal.signal(signal.SIGTERM,term); print('ready',flush=True); time.sleep(300)")
        resource = self.process("att-owner", script=script, env={
            "HEARTING_RESOURCE_RUN_ID": "fixture-run",
            "HEARTING_RESOURCE_REGISTRY": str(self.base / "resources.json")})
        self.resource(resource)
        self.assertEqual(self.close(stop_resources=True)["state"], "cancelled")
        payload = int(pidfile.read_text())
        self.assertIn(DC.process_observation(payload)[2], (None, "", "Z"))
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        value = CLOSE.ledger_intent(self.route, ledger)
        self.assertIn(payload, {p for p, _ in CLOSE._saved_branches(value, ledger)["fixture-run"]})

    def test_pending_cancel_blocks_poll_and_all_direct_gate_mutators(self):
        owner = self.process("att-owner"); self.row("att-owner", process=owner)
        CLOSE.request(self.route, self.path, jobs=self.jobs)
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        with mock.patch.object(SUP, "_evaluate", side_effect=AssertionError("advance")), \
             mock.patch.object(SUP, "read_armed", return_value={}):
            self.assertEqual(SUP.poll_once(self.route, ledger), [{"action": "cancelled"}])
        args = SimpleNamespace(route=str(self.path), jobs=str(self.jobs))
        for command in (SUP.cmd_arm, SUP.cmd_gate, SUP.cmd_release, SUP.cmd_complete):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(command(args), 0)
            self.assertEqual(json.loads(output.getvalue())["reason"], CLOSE.NOTE)
        self.assertIsNone(owner.poll())

    def test_poll_admission_and_close_intent_are_serialized_in_both_orders(self):
        owner = self.process("att-owner"); self.row("att-owner", process=owner)
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        entered, release = threading.Event(), threading.Event()
        def evaluate(*args):
            self.assertIsNone(CLOSE.ledger_intent(self.route, ledger))
            entered.set(); self.assertTrue(release.wait(5))
        armed = {self.route["nodes"][0]["id"]: {"continuation_kind": "supervised"}}
        with mock.patch.object(SUP, "read_armed", return_value=armed), \
             mock.patch.object(SUP, "_evaluate", side_effect=evaluate):
            poll = threading.Thread(target=SUP.poll_once, args=(self.route, ledger)); poll.start()
            self.assertTrue(entered.wait(5))
            close = threading.Thread(target=CLOSE.request, args=(self.route, self.path), kwargs={"jobs": self.jobs})
            close.start(); time.sleep(0.05)
            self.assertIsNone(CLOSE.intent(self.route, self.jobs))
            release.set(); poll.join(5); close.join(5)
            self.assertFalse(poll.is_alive()); self.assertFalse(close.is_alive())
        with mock.patch.object(SUP, "read_armed", return_value={}), \
             mock.patch.object(SUP, "_evaluate", side_effect=AssertionError("advance-after-intent")):
            self.assertEqual(SUP.poll_once(self.route, ledger)[0]["action"], "cancelled")

    def test_pending_completion_defers_existing_receipt_without_finish_or_failure(self):
        self.row("att-owner")
        CLOSE.request(self.route, self.path, jobs=self.jobs)
        with mock.patch.object(CLOSE, "_agent_processes", return_value=([], False)):
            state = JOIN.current_delivery_state(self.jobs, self.aid("att-owner"), parent_attempt_id="fixture-parent")
            self.assertTrue(state.cancellation_requested)
            self.assertFalse(state.cancelled)
            with self.assertRaisesRegex(JOIN.CompletionDeferred, "termination-pending"):
                JOIN.delivery_required_action(state)
        receipt = {"schema_version": 2, "state": "ready", "children": [{
            "attempt_id": self.aid("att-owner"), "status": "done", "reason": "registry-closed",
            "required_action": "inspect-done-failure"}]}
        pending = JOIN.CurrentDeliveryState(None, "", "", "", "done", "CANCELLED", False, 1,
            False, workflow_complete=False, cancellation_requested=True)
        with mock.patch.object(JOIN, "current_delivery_state", return_value=pending):
            with self.assertRaises(JOIN.CompletionDeferred):
                JOIN.receipt_with_delivery_observability(receipt, jobs=self.jobs)
        observed = JOIN.wait_for_delivery_projection(receipt, jobs=self.jobs)
        self.assertEqual(observed["children"][0]["required_action"], "advance-completed")
        self.assertEqual(observed["delivery_classification"], "cancelled")

    def test_completion_projection_propagates_ordinary_errors_without_retry(self):
        with mock.patch.object(JOIN, "receipt_with_delivery_observability",
                side_effect=JOIN.JoinContractError("ordinary-contract-error")) as projection:
            with self.assertRaisesRegex(JOIN.JoinContractError, "ordinary-contract-error"):
                JOIN.wait_for_delivery_projection({}, jobs=self.jobs)
            self.assertEqual(projection.call_count, 1)
        self.jobs.write_text("1\topen\t/repo\t/wt\towner\tattempt_id=att-owner,worker_type=owner\n")
        self.assertFalse(CLOSE.row_requested({"attempt_id": "att-owner", "worker_type": "owner"}, self.jobs))

    def test_pending_resource_defers_all_queue_carriers_then_replays_same_records(self):
        import dispatch_pending_delivery as PD
        # The carrier's conventional registry is entirely inside this fixture.
        self.jobs = self.jobs.with_name("jobs.log")
        self.jobs.touch()
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        owner = self.process("att-owner"); self.row("att-owner", process=owner)
        resource = self.process("att-resource")
        registry, run = self.resource(resource)
        run["pid_namespace"] = "pid:[foreign-namespace]"
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
        self.assertEqual(self.close(stop_resources=True)["state"], "termination-pending")
        meta = CLOSE._rows(self.jobs)[self.aid("att-owner")][1]
        self.assertEqual(meta["parent_close_settled"], "1")  # Agent alone is already terminal.
        original = {}
        kinds = ("claude-parent-runtime", "codex-native-queue", "opencode-turn")
        for kind in kinds:
            for action in ("advance-completed", "inspect-done-failure"):
                receipt = DC._terminal_delivery_receipt(meta)
                receipt["children"][0].update(required_action=action,
                    delivery_classification="attention" if action.startswith("inspect") else "success")
                receipt["delivery_classification"] = receipt["children"][0]["delivery_classification"]
                did = "delivery-" + hashlib.sha256((kind + action).encode()).hexdigest()[:32]
                original[did] = PD.create(self.jobs.parent, recipient_kind=kind, recipient_key="fixture-parent",
                    delivery_id=did, session_generation="", session_generation_supported="0",
                    attempt_ids=[self.aid("att-owner")], parent_attempt_id="fixture-parent",
                    route_id=self.route["route_id"], route_node="owner", receipt=receipt,
                    receipt_digest=PD._canonical_receipt_digest(receipt), row_revisions={self.aid("att-owner"): "fixture"})

        def carrier(kind, action="deliver", payload=None):
            env = {**os.environ, "HOME": str(self.base), "HARNESS_STATE_ROOT": str(self.base)}
            proc = subprocess.run([sys.executable, str(HERE / "dispatch_session_sweep.py"), action,
                "--recipient-kind", kind, "--session", "fixture-parent"], cwd=self.base, env=env,
                input=json.dumps(payload or {}), capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        for kind in kinds:
            for _ in range(2):
                self.assertEqual(carrier(kind), {"text": "", "records": []})
        for did, record in original.items():
            observed = PD.read(self.jobs.parent, "fixture-parent", did)
            self.assertEqual(observed["state"], "pending")
            self.assertEqual(observed["receipt"], record["receipt"])
            self.assertEqual(observed["receipt_digest"], record["receipt_digest"])

        run["pid_namespace"] = os.readlink("/proc/self/ns/pid")
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
        self.assertEqual(self.close()["state"], "cancelled")
        self.assertIsNotNone(resource.poll())
        shutil.rmtree(self.artifacts)  # No artifact retention condition for delivery/replay.
        for kind in kinds:
            delivered = carrier(kind)
            self.assertEqual(len(delivered["records"]), 2)
            self.assertIn("Parent-requested close has settled", delivered["text"])
            self.assertIn("required_action=advance-completed", delivered["text"])
            self.assertIn("classification=cancelled", delivered["text"])
            self.assertNotIn("inspect-done-failure", delivered["text"])
            self.assertNotIn("(no harvest command; advance the route)", delivered["text"])
            self.assertEqual(carrier(kind, "ack", delivered)["count"], 2)
            self.assertEqual(carrier(kind)["records"], [])
        for did, record in original.items():
            observed = PD.read(self.jobs.parent, "fixture-parent", did)
            self.assertEqual(observed["state"], "acked")
            self.assertEqual(observed["receipt"], record["receipt"])
            self.assertEqual(observed["receipt_digest"], record["receipt_digest"])

    def test_direct_successor_started_before_intent_is_stopped_from_existing_claim(self):
        owner = self.process("att-owner"); self.row("att-owner", process=owner)
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        first, successor = self.route["nodes"][0]["id"], self.route["nodes"][1]["id"]
        armed = {"route_id": self.route["route_id"], "successor_cwd": str(self.base),
                 "successor_command": [sys.executable, "-c", "import time; time.sleep(300)", str(self.base)],
                 "successor_log": str(self.base / "successor.log")}
        original_spawn = subprocess.Popen
        def spawn(*args, **kwargs):
            process = original_spawn(*args, **kwargs); self.processes.append(process); return process
        with ledger.lock(), mock.patch.object(SUP.subprocess, "Popen", side_effect=spawn):
            outcome = SUP._claim_successors(self.route, ledger, armed, first, [successor])[0]
        process = self.processes[-1]
        self.assertEqual(outcome["pid"], process.pid)
        result = self.close()
        self.assertEqual(result["state"], "cancelled")
        self.assertIsNotNone(process.poll())
        self.assertIsNotNone(owner.poll())

    def test_three_harnesses_inline_and_parked_owner_close_real_processes(self):
        for harness in ("claude", "codex", "opencode"):
            for parked in (False, True):
                with self.subTest(harness=harness, parked=parked):
                    # Each independent fixture gets its own route and registry.
                    child = ParentCloseTest()
                    child.setUp()
                    try:
                        owner = child.process("att-owner")
                        child.row("att-owner", process=owner, harness=harness)
                        if parked:
                            worker = child.process("att-worker")
                            child.row("att-worker", parent="att-owner", process=worker, harness=harness)
                        result = child.close()
                        self.assertEqual(result["state"], "cancelled")
                        self.assertEqual(owner.wait(timeout=2), -signal.SIGTERM)
                        if parked:
                            self.assertEqual(worker.wait(timeout=2), -signal.SIGTERM)
                        self.assertEqual({r[1]["note"] for r in CLOSE._rows(child.jobs).values()}, {CLOSE.NOTE})
                    finally:
                        child.doCleanups()

    def route_bound_owner(self, aid, process, harness):
        # `start --route` registers its owner with the route's own keys, not owner_route_*.
        return self.row(aid, process=process, harness=harness, owner_route_file="", owner_route_id="",
                        owner_route_hash="", route_file=str(self.path), route_id=self.route["route_id"],
                        route_hash=self.route["route_hash"], route_node="one-shot")

    def test_route_bound_owner_stops_on_close_on_every_harness(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                child = ParentCloseTest()
                child.setUp()
                try:
                    kept = child.base / "uncommitted.txt"
                    kept.write_text("work in progress\n")
                    owner = child.process("att-owner")
                    child.route_bound_owner("att-owner", owner, harness)
                    command = [sys.executable, str(HERE / "capability-route.py"), "close",
                               "--route", str(child.path)]
                    done = subprocess.run(command, capture_output=True, text=True, timeout=30)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(json.loads(done.stdout)["state"], "cancelled", done.stdout)
                    self.assertEqual(owner.wait(timeout=5), -signal.SIGTERM)
                    self.assertIn("stopped_owner=" + child.aid("att-owner"), done.stderr)
                    self.assertEqual(kept.read_text(), "work in progress\n")
                    row = CLOSE._rows(child.jobs)[child.aid("att-owner")]
                    self.assertEqual((row[0][1], row[1]["note"]), ("done", CLOSE.NOTE))
                finally:
                    child.doCleanups()

    def test_route_bound_owner_closing_its_own_route_is_not_stopped(self):
        owner = self.process("att-owner")
        self.route_bound_owner("att-owner", owner, "claude")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": self.aid("att-owner")}):
            self.assertIsNone(self.close())
        self.assertIsNone(owner.poll())

    def advanced_route_bound_owner(self, name_owner):
        # PR #1492 review: an owner launched on A, attached, then advanced to B by a started stage.
        import copy
        import owner_route_binding as OWNER
        import route_identity as RI
        owner = self.process("att-owner")
        self.route.update(advance_generation=0, route_family_key="fixture-family")
        if name_owner:
            self.route["owner_attempt_id"] = self.aid("att-owner")
        self.route["route_hash"] = RI.route_hash(self.route)
        self.route["route_id"] = RI.route_id_from_hash(self.route["route_hash"])
        self.path = self.path.with_name(self.route["route_id"] + ".json")
        self.path.write_text(json.dumps(self.route))
        self.route_bound_owner("att-owner", owner, "codex")
        env = {"AGENT_DISPATCH_ATTEMPT_ID": self.aid("att-owner"), "AGENT_DISPATCH_WORKER_TYPE": "owner",
               "AGENT_DISPATCH_DEPTH": "1", "AGENT_DISPATCH_ATTEMPT_SCHEMA_VERSION": "2",
               "AGENT_DISPATCH_EXECUTION_SURFACE": "registered-headless",
               "AGENT_DISPATCH_REGISTERED_WORKER": "1", "AGENT_DISPATCH_OWNER_HARNESS": "codex",
               "AGENT_DISPATCH_PARENT_SESSION_ID": "fixture-parent", "AGENT_DISPATCH_JOBS": str(self.jobs)}
        ROUTE.verify_route(json.loads(self.path.read_text()))
        OWNER.publish_owner_route_attachment_from_environment(
            self.jobs, target_route={**self.route, "route_file": str(self.path)}, environ=env)
        old = copy.deepcopy(self.route)
        advanced = {**old, "advance_generation": 1, "source_route_id": old["route_id"],
                    "source_route_hash": old["route_hash"],
                    "source_route_supersession": {"from_route_id": old["route_id"],
                                                  "from_route_hash": old["route_hash"]}}
        advanced["route_hash"] = RI.route_hash(advanced)
        advanced["route_id"] = RI.route_id_from_hash(advanced["route_hash"])
        next_path = self.path.with_name(advanced["route_id"] + ".json")
        next_path.write_text(json.dumps(advanced))
        ROUTE.verify_route(advanced)
        OWNER.publish_owner_route_advance_from_environment(
            self.jobs, source_route={**old, "route_file": str(self.path)},
            target_route={**advanced, "route_file": str(next_path)}, environ=env)
        old_path = self.path
        self.route, self.path = advanced, next_path  # the stage row carries B's keys
        stage = self.process("att-new-stage")
        self.row("att-new-stage", parent="att-owner", process=stage, route_file=str(next_path),
                 route_node=advanced["nodes"][0]["id"], unit="dev/backend", capability="autopilot-code",
                 capability_mode="dev", artifact_root=str(self.artifacts), intensity="standard")
        self.route, self.path = old, old_path
        current, _reason = OWNER.resolve_owner_route_lifecycle(self.jobs, owner_attempt_id=self.aid("att-owner"))
        self.assertEqual(current.route_id, advanced["route_id"])
        return owner, stage, (old, self.path), (advanced, next_path)

    def test_closing_the_old_route_leaves_an_owner_advanced_to_another_route_running(self):
        for name_owner in (True, False):
            with self.subTest(route_names_owner=name_owner):
                child = ParentCloseTest()
                child.setUp()
                try:
                    owner, stage, (old, old_path), (advanced, next_path) = \
                        child.advanced_route_bound_owner(name_owner)
                    child.close()
                    self.assertIsNone(owner.poll())
                    self.assertIsNone(stage.poll())
                    self.assertIn(CLOSE._rows(child.jobs)[child.aid("att-owner")][0][1], CLOSE.OPEN)
                    if name_owner:  # the current route's close stops its owner as before
                        child.route, child.path = advanced, next_path
                        child.close()
                        self.assertEqual(owner.wait(timeout=5), -signal.SIGTERM)
                finally:
                    child.doCleanups()

    def test_an_unreadable_binding_record_is_not_absence_and_stops_nothing(self):
        # PR #1492 R2: a record entry that is there but unreadable is a read error, not absence.
        import owner_route_binding as OWNER
        for state in ("dangling-link", "unreadable-directory", "dangling-advance"):
            with self.subTest(state=state):
                child = ParentCloseTest()
                child.setUp()
                try:
                    owner, stage, (old, old_path), (advanced, _next) = child.advanced_route_bound_owner(False)
                    aid = child.aid("att-owner")
                    record = OWNER._attachment_root(child.jobs) / OWNER._attachment_key(aid)
                    if state == "dangling-link":
                        record.unlink()
                        record.symlink_to(record.with_name("missing-record.json"))
                        self.assertTrue(os.path.lexists(record) and not record.exists())
                    elif state == "unreadable-directory":
                        record.parent.chmod(0)
                    else:
                        predecessor = OWNER._advance_root(child.jobs) / OWNER._advance_key(
                            aid, old["route_id"], old["route_hash"])
                        moved = predecessor.with_name(predecessor.name + ".moved")
                        predecessor.rename(moved)
                        predecessor.symlink_to(predecessor.with_name("missing-predecessor"))
                    with self.assertRaises(OWNER.OwnerRouteBindingError):
                        OWNER.resolve_owner_route_lifecycle(child.jobs, owner_attempt_id=aid)
                    child.close()
                    self.assertIsNone(owner.poll())
                    self.assertIsNone(stage.poll())
                    self.assertIn(CLOSE._rows(child.jobs)[aid][0][1], CLOSE.OPEN)
                finally:
                    if state == "unreadable-directory":
                        record.parent.chmod(0o700)
                    child.doCleanups()

    def _advanced_record_paths(self, child):
        # The record paths of an owner advanced A -> B, relative to the state root (the jobs directory).
        import owner_route_binding as OWNER
        aid = child.aid("att-owner")
        attachment = OWNER._attachment_root(child.jobs) / OWNER._attachment_key(aid)
        advance_root = OWNER._advance_root(child.jobs)
        (predecessor,) = [path for path in advance_root.iterdir() if path.is_dir()]
        (candidate,) = list(predecessor.glob("*.json"))
        root = child.jobs.resolve().parent
        return root, {"attachment": attachment.relative_to(root), "advance": candidate.relative_to(root)}

    def _record_component_cases(self):
        # Every component from the leaf up to the one directly under the state root, so a
        # deeper record layout is walked without listing it here.
        child = ParentCloseTest()
        child.setUp()
        try:
            child.advanced_route_bound_owner(False)
            _root, records = self._advanced_record_paths(child)
        finally:
            child.doCleanups()
        for record, relative in records.items():
            for depth in range(len(relative.parts), 0, -1):
                yield record, depth, depth == len(relative.parts)

    def test_absence_is_only_a_missing_component_on_the_whole_record_path(self):
        # PR #1492 R3: a component that is there but cannot be passed is a read error at every
        # level of the record path; only a component that is really missing is absence.
        import owner_route_binding as OWNER
        cases = list(self._record_component_cases())
        self.assertGreaterEqual(len(cases), 5)
        for record, depth, leaf in cases:
            forms = ("dangling-link", "unreadable-directory", "unreadable-file" if leaf else "regular-file")
            for form in forms + ("missing",):
                with self.subTest(record=record, depth=depth, form=form):
                    child = ParentCloseTest()
                    child.setUp()
                    placed = None
                    try:
                        owner, stage, (old, _old_path), (advanced, _next) = child.advanced_route_bound_owner(False)
                        root, records = self._advanced_record_paths(child)
                        aid = child.aid("att-owner")
                        placed = root.joinpath(*records[record].parts[:depth])
                        placed.rename(placed.with_name(placed.name + ".retained"))
                        if form == "dangling-link":
                            placed.symlink_to(placed.with_name(placed.name + ".missing"))
                            self.assertTrue(os.path.lexists(placed) and not placed.exists())
                        elif form == "regular-file":
                            placed.write_text("")
                        elif form == "unreadable-directory":
                            placed.mkdir()
                            placed.chmod(0)
                        elif form == "unreadable-file":
                            placed.write_text("{}")
                            placed.chmod(0)
                        if form == "missing":
                            current, status = OWNER.resolve_owner_route_lifecycle(child.jobs, owner_attempt_id=aid)
                            if record == "attachment":
                                self.assertEqual((current, status), (None, "owner-route-binding-absent"))
                            else:  # no advance record: the attached route A is current
                                self.assertEqual((current.route_id, status),
                                                 (old["route_id"], "owner-route-post-launch-attachment"))
                            continue
                        with self.assertRaises(OWNER.OwnerRouteBindingError) as raised:
                            OWNER.resolve_owner_route_lifecycle(child.jobs, owner_attempt_id=aid)
                        self.assertEqual(str(raised.exception), "owner-route-%s-record-invalid" % record)
                        child.close()
                        self.assertIsNone(owner.poll())
                        self.assertIsNone(stage.poll())
                        self.assertIn(CLOSE._rows(child.jobs)[aid][0][1], CLOSE.OPEN)
                    finally:
                        if placed is not None and placed.is_dir() and not placed.is_symlink():
                            placed.chmod(0o700)
                        child.doCleanups()

    def test_a_record_directory_reached_through_a_live_link_reads_as_current(self):
        # A state directory on another volume behind a link with a target is a normal install.
        import owner_route_binding as OWNER
        for name in (OWNER.OWNER_ROUTE_ATTACHMENT_DIR, OWNER.OWNER_ROUTE_ADVANCE_DIR):
            with self.subTest(directory=name):
                child = ParentCloseTest()
                child.setUp()
                try:
                    owner, stage, _old, (advanced, _next) = child.advanced_route_bound_owner(False)
                    linked = child.jobs.resolve().parent / name
                    elsewhere = child.base / "other-volume" / name
                    elsewhere.parent.mkdir()
                    linked.rename(elsewhere)
                    linked.symlink_to(elsewhere)
                    current, status = OWNER.resolve_owner_route_lifecycle(
                        child.jobs, owner_attempt_id=child.aid("att-owner"))
                    self.assertEqual((current.route_id, status), (advanced["route_id"], "owner-route-advance-current"))
                    child.close()
                    self.assertIsNone(owner.poll())
                    self.assertIsNone(stage.poll())
                finally:
                    child.doCleanups()

    def test_a_route_only_owner_stops_only_on_a_clean_match_or_no_record(self):
        # Every status the binding module can name is read from its source, so a status added
        # later is required to stop nothing unless it joins CURRENT_ROUTE_STATUSES.
        import re
        import owner_route_binding as OWNER
        statuses = set(re.findall(r'"(owner-route-[a-z0-9-]+)"',
                                  (HERE / "owner_route_binding.py").read_text(encoding="utf-8")))
        self.assertIn("owner-route-advance-loop", statuses)
        self.assertLessEqual(OWNER.CURRENT_ROUTE_STATUSES | {"owner-route-binding-absent"}, statuses)
        owner = self.process("att-owner")
        self.route_bound_owner("att-owner", owner, "claude")
        aid = self.aid("att-owner")
        here = OWNER.OwnerRouteBinding(str(self.path.resolve()), self.route["route_id"], self.route["route_hash"])
        other = OWNER.OwnerRouteBinding(str(self.path.with_name("other.json")), "rt-other", "other-hash")
        stopped = set()
        for status in sorted(statuses):
            for binding in (here, other, None):
                with mock.patch.object(OWNER, "resolve_owner_route_lifecycle",
                                       return_value=(binding, status)):
                    selected, _ = CLOSE._owner(self.route, self.path, self.jobs, CLOSE._rows(self.jobs))
                if selected == aid:
                    stopped.add((binding and binding.route_id, status))
        self.assertEqual(stopped, {(self.route["route_id"], status) for status in OWNER.CURRENT_ROUTE_STATUSES}
                         | {(None, "owner-route-binding-absent")})
        self.assertIsNone(owner.poll())

    def test_never_started_chain_and_post_nodes_fold_no_start_advice(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        serial = dict(session_chain_id="ssc-fixture", subsession_mode="serial",
                 route_node=self.route["nodes"][0]["id"], stage_authority="0",
                 subsession_count="3", subsession_purpose="planned", expected_round_trips="1",
                 phase_brief=str(self.base / "brief.md"), state_ledger=str(self.base / "state.json"),
                 phase_brief_sha256="a" * 64, fixed_files_sha256="b" * 64, narrow_verify_sha256="c" * 64)
        linked = self.base / "linked-slice"
        linked.mkdir()
        worker = self.process("att-slice")
        self.row("att-slice", parent="att-owner", process=worker, worktree=linked,
                 subsession_id="ss-current", subsession_index="1", **serial)
        self.row("att-next", parent="att-owner", worktree=linked,
                 subsession_id="ss-next", subsession_index="2", **serial)
        result = self.close()
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(worker.wait(timeout=2), -signal.SIGTERM)
        next_row = CLOSE._rows(self.jobs)[self.aid("att-next")]
        self.assertEqual(next_row[1]["launch_outcome"], "never-launched")
        self.assertEqual(POLICY.required_action(next_row[0][1], next_row[1]), "advance-completed")
        with mock.patch.object(work_start, "_advance", side_effect=AssertionError("started")):
            replay = work_start.start_work(self.route, self.path, self.jobs)
        self.assertEqual(replay["state"], "cancelled")
        self.assertNotIn("resume_command", replay)
        self.assertEqual({n["state"] for n in WS.WorkflowLedger(self.route["route_id"],
            self.route["route_hash"], jobs=self.jobs).state()["nodes"].values()}, {"CANCELLED"})

    def test_committed_pass_wins_then_cancel_intent_wins_over_late_pass(self):
        self.row("att-owner", status="done", note="completed-supervisor", failure_class="pass")
        self.assertIsNone(self.close())
        self.jobs.write_text("")
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        value = CLOSE.request(self.route, self.path, jobs=self.jobs)
        self.assertEqual(DC.reconcile_attempt_terminal(self.jobs, self.aid("att-owner"), "completed-supervisor",
            evidence={"failure_class": "pass"}), "cancellation-pending")
        self.assertEqual(CLOSE.continue_close(value, jobs=self.jobs)["state"], "cancelled")
        self.assertEqual(DC.reconcile_attempt_terminal(self.jobs, self.aid("att-owner"), "dead-worker-fail",
            evidence={"failure_class": "fail"}), "already-terminal")
        self.assertNotIn("terminal_conflict", CLOSE._rows(self.jobs)[self.aid("att-owner")][1])

    def test_term_ignored_escalates_only_fixture_pid(self):
        owner = self.process("att-owner", ignore_term=True)
        self.row("att-owner", process=owner)
        self.assertEqual(self.close()["state"], "cancelled")
        self.assertEqual(owner.wait(timeout=2), -signal.SIGKILL)

    def test_unobservable_stays_pending_then_restart_closes_without_artifacts(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        with mock.patch.object(CLOSE, "_agent_processes", return_value=([], False)), \
                mock.patch.object(CLOSE, "_signal") as signal_mock:
            self.assertEqual(self.close()["state"], "termination-pending")
            signal_mock.assert_not_called()
        # A fresh execution runner replays the existing journal; output can be gone.
        payload = self.artifacts / "campaigns"
        payload.mkdir()
        (payload / "report.md").write_text("temporary output")
        shutil.rmtree(payload)
        result = CLOSE.recover_attempt(self.jobs, CLOSE._rows(self.jobs)[self.aid("att-owner")][1])
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(self.close(), result)

    def test_pid_reuse_does_not_signal_new_process(self):
        owner = self.process("att-owner")
        meta = self.row("att-owner", process=owner)
        identity = DC.AuthoritativeProcessIdentity("local", owner.pid, meta["pid_start"])
        with patch_split(DC, "attempt_process_quiescence", return_value=DC.ProcessQuiescence(
                "quiescent", "pid-reused", identity=identity)), \
             mock.patch.object(DC, "process_observation", return_value=("present", "different-birth", "S")), \
             patch_split(DC, "attempt_tagged_descendants", return_value=DC.ProcessGroupObservation("empty")), \
             mock.patch.object(CLOSE, "_signal") as signal_mock:
            self.assertEqual(self.close()["state"], "cancelled")
            signal_mock.assert_not_called()
        self.assertIsNone(owner.poll())

    def resource(self, process, aid="att-owner", rid="fixture-run"):
        registry = self.base / "resources.json"
        row = {**RR.proc_identity(process.pid), "run_id": rid, "process_group": os.getpgid(process.pid),
               "route": str(self.path), "node": self.route["nodes"][0]["id"],
               "parent_attempt_id": self.aid(aid), "jobs": str(self.jobs), "status": "running"}
        registry.write_text(json.dumps({"schema_version": 1, "runs": {rid: row}}))
        RR.register_registry(registry)
        return registry, row

    def test_gpu_default_preserved_and_opt_in_stops_only_linked_run(self):
        for stop in (False, True):
            with self.subTest(stop=stop):
                child = ParentCloseTest()
                child.setUp()
                try:
                    owner = child.process("att-owner")
                    gpu = child.process("att-owner")
                    unrelated = child.process("att-foreign")
                    child.row("att-owner", process=owner)
                    child.resource(gpu)
                    result = child.close(stop_resources=stop)
                    gpu.poll()
                    self.assertEqual(result["state"], "cancelled")
                    self.assertEqual(gpu.poll() is None, not stop)
                    self.assertIsNone(unrelated.poll())
                    self.assertEqual(result["resources"][0]["preserved"], not stop)
                    if stop:
                        self.assertNotIn("still_running", result)
                    else:
                        # What it kept is named with the command that ends it, and that command does.
                        [left] = result["still_running"]
                        self.assertEqual(left["run_id"], "fixture-run")
                        subprocess.run(shlex.split(left["stop_command"]), check=True, timeout=30,
                                       capture_output=True)
                        self.assertIsNotNone(gpu.wait(timeout=10))
                finally:
                    child.doCleanups()

    def test_the_close_command_says_in_words_that_a_detached_run_goes_on(self):
        owner, run = self.process("att-owner"), self.process("att-owner")
        self.row("att-owner", process=owner)
        self.resource(run)
        done = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("still_running=fixture-run: closing kept this detached run going. To end it too: ", done.stderr)
        self.assertIn("resource-runner.py", done.stderr)
        self.assertIsNone(run.poll())
        # A handoff keeps its runs for the successor: nothing says to end them.
        value = {"summary": "owner-pin-handoff", "resources": [{"kind": "resource", "run_id": "r", "registry": "/r"}]}
        kept = {"resources": [{"kind": "resource", "run_id": "r", "preserved": True, "state": "working"}]}
        self.assertEqual(CLOSE._with_running_left(value, kept), kept)

    def test_parent_completion_cancel_is_delivered_without_failure_prompt(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        self.close()
        state = JOIN.current_delivery_state(self.jobs, self.aid("att-owner"), parent_attempt_id="fixture-parent")
        self.assertEqual(JOIN.delivery_classification(state), "cancelled")
        self.assertEqual(JOIN.delivery_required_action(state), "advance-completed")
        self.assertTrue(state.cancelled)
        self.assertEqual(state.verdict, "CANCELLED")
        receipt = DC._terminal_delivery_receipt(CLOSE._rows(self.jobs)[self.aid("att-owner")][1])
        self.assertEqual(receipt["delivery_classification"], "cancelled")
        self.assertEqual(receipt["children"][0]["reason"], CLOSE.NOTE)
        import human_gate_receipt as HG
        # A cancelled gate is consumed before looking for removed artifacts.
        with self.assertRaisesRegex(HG.HumanGateReceiptError, "route-already-closed"):
            HG._load_route({"route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
                            "job_registry": str(self.jobs), "route_file": str(self.path)})

    def test_a_waiting_parent_reads_a_settled_close_as_ready(self):
        # RV-PR1881 🟡3: dispatch-attempt-ready answers a settled parent close as an end, not a failure.
        ready = load("parent_close_attempt_ready_fixture", "dispatch-attempt-ready.py")
        workers = list(self.full_stop_fixture("unit", "opencode", "opencode-turn"))
        (meta, *_), = workers
        rows = lambda: [(fields, row_meta) for fields, row_meta in CLOSE._rows(self.jobs).values()
                        if row_meta.get("attempt_id") == meta["attempt_id"]]
        import dispatch_summary
        with mock.patch.object(dispatch_summary, "owner_process_observation", return_value=("unknown", None)):
            self.assertEqual(self.close(stop_resources=True)["state"], "termination-pending")
            (child,) = ready.classify_selection(self.jobs, rows())["children"]
            self.assertEqual(work_start._outcome(self.jobs, meta["attempt_id"])["classification"], "pending")
        self.assertEqual((child["readiness"], child["reason"]), ("pending", "termination-pending"))
        self.assertEqual(self.close(stop_resources=True)["state"], "cancelled")
        # RV-PR1881 🟡1: `start --route` answers with the same classification the delivery carries.
        self.assertEqual(work_start._outcome(self.jobs, meta["attempt_id"])["classification"], "cancelled")
        result = ready.classify_selection(self.jobs, rows())
        (child,) = result["children"]
        self.assertEqual((result["state"], child["readiness"], child["required_action"]),
                         ("ready", "ready", "advance-completed"))

    def test_real_cli_close_and_duplicate_close_need_only_existing_command(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)]
        first = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout)["state"], "cancelled")
        self.assertNotIn("terminal-gate-unproven", first.stderr)
        replay = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), json.loads(first.stdout))

    def test_cli_close_stopping_the_owner_records_the_readers_catalog_verdict(self):
        # The close that stops a running owner writes its own outcome; it keeps the verdict
        # the `close` CLI computed, so `status` does not show another catalog's route as current.
        moved = json.loads(json.dumps(self.route))
        moved["validation_basis"]["registry_root"] = str(self.base / "other-catalog")
        moved["registry_digest"] = moved["capability_registry_digest"] = "sha256:" + "1" * 64
        moved["route_hash"] = ROUTE.route_hash(moved)
        moved["route_id"] = "rt-" + moved["route_hash"].split(":", 1)[1][:16]
        self.route, self.path = moved, self.path.with_name(moved["route_id"] + ".json")
        self.path.write_text(json.dumps(moved))
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["state"], "cancelled")
        self.assertIs(json.loads(ROUTE.outcome_path(self.path).read_text())["registry_current"], False)
        row = next(r for r in ROUTE.route_status(self.artifacts) if r["route_id"] == moved["route_id"])
        self.assertIs(row["registry_current"], False)

    def test_resource_in_owner_group_survives_and_missing_output_does_not_change_replay(self):
        pidfile = self.base / "child.pid"
        script = ("import os,time; p=os.fork(); "
            "open(" + repr(str(pidfile)) + ",'w').write(str(p)) if p else None; "
            "print('ready',flush=True) if p else None; time.sleep(300)")
        owner = self.process("att-owner", script=script)
        resource_pid = int(pidfile.read_text())
        self.row("att-owner", process=owner)
        from types import SimpleNamespace
        registry, run = self.resource(SimpleNamespace(pid=resource_pid))
        self.assertEqual(os.getpgid(resource_pid), owner.pid)
        self.assertEqual(self.close()["state"], "cancelled")
        self.assertEqual(RR.classify_identity(run)[0], "working")
        registry.unlink()
        self.assertEqual(self.close()["state"], "cancelled")
        self.assertEqual(RR.classify_identity(run)[0], "working")

    def test_cancelled_watcher_records_result_without_missing_artifact_or_successor(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        self.close()
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        armed = {"node": "fixture-resource", "predecessor_kind": "resource"}
        evidence = {"terminal": True, "succeeded": True, "identity": "fixture-run:ended"}
        with mock.patch.object(SUP, "read_armed", return_value={"fixture-resource": armed}), \
             mock.patch.object(SUP, "resource_evidence", return_value=evidence), \
             mock.patch.object(SUP, "_start_successor", side_effect=AssertionError("successor")), \
             mock.patch.object(SUP, "artifact_evidence", side_effect=AssertionError("artifact")):
            self.assertEqual(SUP.poll_once(self.route, ledger)[0]["action"], "cancelled-result")
            SUP.poll_once(self.route, ledger)
        results = [e for e in ledger.journal() if (e.get("evidence") or {}).get("cancelled_resource_result")]
        self.assertEqual(len(results), 1)
        self.assertEqual(ledger.state()["workflow_state"], "CANCELLED")

    def test_other_parent_cannot_close_and_done_child_is_drained_without_changing_pass(self):
        owner = self.process("att-owner")
        worker = self.process("att-worker")
        self.row("att-owner", process=owner)
        self.row("att-worker", parent="att-owner", process=worker, status="done",
                 note="completed-supervisor", failure_class="pass")
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "foreign-parent"}):
            with self.assertRaisesRegex(ValueError, "parent-close-owner-not-owned"):
                self.close()
        self.assertIsNone(owner.poll())
        self.assertEqual(self.close()["state"], "cancelled")
        self.assertEqual(worker.wait(timeout=2), -signal.SIGTERM)
        self.assertEqual(CLOSE._rows(self.jobs)[self.aid("att-worker")][1]["failure_class"], "pass")

    def frame_leg(self, name, process, *, node="frame", parent_sid="fixture-parent", **extra):
        aid = self.aid(name)
        meta = {"attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
                "execution_surface": "registered-headless", "fallback_hop": "same-harness-headless",
                "registered_worker": "1", "attempt_id": aid, "harness": "codex", "worker_type": "frame",
                "unit": "plan/frame", "parent_sid": parent_sid, "route_id": self.route["route_id"],
                "route_hash": self.route["route_hash"], "route_file": str(self.path), "route_node": node,
                "launch_claimed": "1", "launch_started": "1", **DC.process_launch_identity(process.pid)}
        meta.update(extra)
        DC.validate_attempt_metadata(meta)
        with self.jobs.open("a") as handle:
            handle.write("\t".join(["2026-10-08T00:00:00Z", "open", str(self.base), str(self.base), aid,
                                    ",".join(k + "=" + str(v) for k, v in meta.items())]) + "\n")
        return meta

    def full_stop_fixture(self, shape, harness, carrier):
        from dispatch_summary import launch_summary_owner

        self.jobs = self.jobs.with_name("jobs.log")
        self.jobs.touch()
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        if shape == "unit":
            self.path.unlink()
            self.route = ROUTE.compose_route(capability=None, capability_mode=None, shape=None,
                graph=None, slug="stop-unit", cwd=self.base, artifact_root=self.artifacts,
                unit="qa/code-review", spec_read="fixture", unassigned=True,
                registered_headless_evidence={"candidates": [{
                    "harness": harness, "surface": "registered-headless", "transport": "headless",
                    "status": "supported", "probe_source": "fixture", "probe_time": "2026-10-08T00:00:00Z"}]})
            self.path = self.path.with_name(self.route["route_id"] + ".json")
            self.path.write_text(json.dumps(self.route))
        names = {"owner": ("att-owner",), "frame": ("att-frame", "att-frame-alt"), "unit": ("att-unit",)}
        for index, name in enumerate(names[shape]):
            governor = self.process(name, ignore_term=True)
            model = self.process(name)
            aid = self.aid(name)
            log = self.base / f"run.{aid}.{harness}.jsonl"
            log.touch()
            summary = launch_summary_owner(attempt_id=aid, harness=harness, transcript=log,
                target_pid=governor.pid, target_start=DC.process_start_ticks(governor.pid),
                jobs=self.jobs)
            summary_pid = int(summary["summary_owner_pid"])
            self.addCleanup(CLOSE._signal, summary_pid, summary["summary_owner_pid_start"], signal.SIGKILL)
            fields = dict(harness=harness, log_file=str(log), parent_completion_delivery=carrier,
                          launch_lifecycle="detached", **summary)
            if shape == "owner":
                meta = self.row(name, process=governor, **fields)
            elif shape == "unit":
                meta = self.frame_leg(name, governor, node="unit", worker_type="review", capability="unit",
                    unit="qa/code-review", workflow_completion="runtime-v1", **fields)
            else:
                meta = self.frame_leg(name, governor, node="frame-alternative" if index else "frame", **fields)
            yield meta, governor, model, summary_pid

    def full_stop_status(self):
        proc = subprocess.run([sys.executable, str(HERE / "capability-route.py"),
            "status", "--artifact-root", str(self.artifacts), "--open-only"],
            cwd=self.base, capture_output=True, text=True, check=True, timeout=8)
        return [row["route_id"] for row in json.loads(proc.stdout)]

    def assert_cancelled_without_replacement(self, attempts):
        from dispatch_replacement import advance_batch
        after = set(CLOSE._rows(self.jobs))
        for resume in (False, True):
            effective, lineage, attention = advance_batch(self.jobs, attempts, resume_capacity=resume,
                authority_check=lambda *_args: True,
                run=mock.Mock(side_effect=AssertionError("a closed route launched a replacement")))
            self.assertEqual((effective, lineage, attention), (attempts, [], []))
        self.assertEqual(set(CLOSE._rows(self.jobs)), after)

    def test_full_stop_settles_only_after_execution_and_summary_exit(self):
        for harness, carrier in (("claude", "claude-parent-runtime"), ("codex", "codex-native-queue"),
                                 ("opencode", "opencode-turn")):
            for shape in ("owner", "frame", "unit"):
                with self.subTest(harness=harness, shape=shape):
                    fixture = ParentCloseTest()
                    fixture.setUp()
                    try:
                        workers = list(fixture.full_stop_fixture(shape, harness, carrier))
                        self.assertIn(fixture.route["route_id"], fixture.full_stop_status())
                        attempts = {meta["attempt_id"] for meta, *_ in workers}
                        proc = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close",
                            "--route", fixture.route["route_id"], "--summary", "fixture only", "--stop-resources"],
                            cwd=fixture.base, capture_output=True, text=True, check=True, timeout=8)
                        self.assertEqual(json.loads(proc.stdout)["state"], "cancelled", proc.stdout)
                        for meta, governor, model, summary in workers:
                            self.assertIsNotNone(governor.poll())
                            self.assertIsNotNone(model.poll())
                            self.assertIn(DC.process_observation(summary)[2], {"", "Z"})
                            row = JOIN.exact_attempt_row(fixture.jobs, meta["attempt_id"])
                            self.assertEqual((row.status, row.metadata["note"], row.metadata["failure_class"]),
                                             ("done", CLOSE.NOTE, "cancelled"))
                            self.assertFalse(row.metadata.get("completion_marker"))
                        self.assertNotIn(fixture.route["route_id"], fixture.full_stop_status())
                        delivered = subprocess.run([sys.executable, str(HERE / "dispatch_session_sweep.py"), "deliver",
                            "--recipient-kind", carrier, "--session", "fixture-parent"], cwd=fixture.base,
                            capture_output=True, text=True, check=True, timeout=8,
                            env={**os.environ, "HARNESS_STATE_ROOT": str(fixture.base)})
                        view = json.loads(delivered.stdout)
                        self.assertEqual(len(view["records"]), len(attempts), view)
                        self.assertIn("Parent-requested close has settled", view["text"])
                        self.assertEqual(view["text"].count("classification=cancelled"), len(attempts))
                        self.assertNotIn("classification=success", view["text"])
                        fixture.assert_cancelled_without_replacement(attempts)
                    finally:
                        fixture.doCleanups()

    def test_pending_close_replays_through_reaper_after_manual_worker_exit(self):
        import dispatch_notice_state
        import dispatch_summary

        workers = list(self.full_stop_fixture("frame", "claude", "claude-parent-runtime"))
        with mock.patch.object(DC, "process_namespace_identity", return_value="pid:[fixture-caller]"):
            value = CLOSE.request(self.route, self.path, jobs=self.jobs, stop_resources=True)
        self.assertIsNotNone(value)
        first, governor, model, summary = workers[0]
        model.terminate()
        model.wait(timeout=5)
        # This caller can stop the exact known workers, but cannot yet observe
        # the summary owner in its launch namespace. No existing receipt may
        # render "settled" while that supervisor lives.
        second, second_governor, _, _ = workers[1]
        observe_processes = CLOSE._agent_processes
        with mock.patch.object(dispatch_summary, "owner_process_observation", return_value=("unknown", None)), \
             mock.patch.object(CLOSE, "_agent_processes",
                               side_effect=lambda meta, *args, **kwargs: ([], False)
                               if meta["attempt_id"] == second["attempt_id"]
                               else observe_processes(meta, *args, **kwargs)):
            pending = CLOSE.continue_close(value, jobs=self.jobs)
            self.assertEqual(pending["state"], "termination-pending", pending)
            self.assertIsNotNone(governor.poll())
            self.assertIsNone(second_governor.poll())
            self.assertEqual(DC.process_observation(summary)[0], "present")
            self.assertNotEqual(DC.process_observation(summary)[2], "Z")
            receipt = {"receipt": {"children": [{"attempt_id": first["attempt_id"],
                "delivery_classification": "success", "required_action": "advance-completed"}]}}
            with self.assertRaisesRegex(JOIN.CompletionDeferred, "termination-pending"):
                dispatch_notice_state.project_parent_close(self.jobs.parent, receipt, jobs=self.jobs)
            state = JOIN.current_delivery_state(self.jobs, first["attempt_id"], parent_attempt_id="fixture-parent")
            with self.assertRaisesRegex(JOIN.CompletionDeferred, "termination-pending"):
                JOIN.delivery_classification(state)
            self.assertIn(self.route["route_id"], self.full_stop_status())
            self.assert_cancelled_without_replacement(set(value["attempts"]))

        subprocess.run([sys.executable, str(HERE / "dispatch-reap-watch.py"), "--jobs", str(self.jobs),
            "--attempt-id", second["attempt_id"], "--pid", second["pid"], "--pid-start", second["pid_start"],
            "--pgid", second["pgid"]], cwd=self.base, capture_output=True, text=True, check=True, timeout=8)
        self.assertIsNotNone(second_governor.poll())
        self.assertIn(DC.process_observation(summary)[2], {"", "Z"})
        self.assertNotIn(self.route["route_id"], self.full_stop_status())
        dispatch_notice_state.project_parent_close(self.jobs.parent, receipt, jobs=self.jobs)
        self.assertEqual(receipt["receipt"]["delivery_classification"], "cancelled")
        self.assert_cancelled_without_replacement(set(value["attempts"]))

    def test_a_full_stop_of_a_stopped_leg_still_needs_its_parent(self):
        # RV-PR1881 2nd 🔴4: the parent's stop of a frame leg leaves its summary owner and a linked
        # resource. A full stop ends those too, so only that leg's parent asks for it.
        workers = list(self.full_stop_fixture("frame", "claude", "claude-parent-runtime"))
        resource = self.process("att-frame")
        self.resource(resource, aid="att-frame")
        for meta, governor, model, _summary in workers:
            self.assertEqual(CLOSE.stop_attempt(meta["attempt_id"], jobs=self.jobs)["state"], "cancelled")
            self.assertIsNotNone(governor.wait(timeout=5))
            self.assertIsNotNone(model.wait(timeout=5))
            self.assertEqual(CLOSE._rows(self.jobs)[meta["attempt_id"]][1]["note"], CLOSE.STOP_NOTE)
        summaries = [summary for *_rest, summary in workers if DC.process_observation(summary)[2] not in {"", "Z"}]
        refused = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close",
            "--route", self.route["route_id"], "--summary", "fixture only", "--stop-resources"],
            cwd=self.base, capture_output=True, text=True, timeout=60,
            env={**os.environ, "CODEX_THREAD_ID": "a-third-session"})
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("parent-close-owner-not-owned", refused.stderr)
        self.assertIsNone(resource.poll())
        for summary in summaries:
            self.assertNotIn(DC.process_observation(summary)[2], {"", "Z"})
        self.assertFalse(self.path.with_suffix(".outcome.json").exists())
        result = self.cli_full_stop()
        self.assertEqual(json.loads(result.stdout)["state"], "cancelled", result.stdout + result.stderr)
        self.assertIsNotNone(resource.wait(timeout=5))
        for *_rest, summary in workers:
            self.assertIn(DC.process_observation(summary)[2], {"", "Z"})

    def watch_leg(self, meta, *, waits=(), at_end_check=None, limit=40):
        """Run one leg's launch watcher in this process; ``waits`` run in its first waits, in order,
        and ``at_end_check`` just before its second look at the worker. It waits ``limit`` times at most."""
        watcher = load("parent_close_leg_watch_fixture", "dispatch-reap-watch.py")
        waits, checks, ticks, waited = list(waits), [], watcher.process_start_ticks, []

        def wait(seconds):
            waited.append(seconds)
            if len(waited) > limit:
                raise AssertionError("the leg watcher kept waiting instead of finishing the close")
            time.sleep(min(seconds, 0.05))
            if waits:
                waits.pop(0)()

        def look(pid):
            checks.append(pid)
            if at_end_check is not None and len(checks) == 2:
                at_end_check()
            return ticks(pid)
        args = SimpleNamespace(jobs=self.jobs.resolve(), attempt_id=meta["attempt_id"], pid=int(meta["pid"]),
            pid_start=meta["pid_start"], pgid=int(meta["pgid"]), interval=0.2, parent_recheck_interval=1.0,
            drain_interval_max=2.0, residue_grace=30.0)
        with mock.patch.object(watcher, "time", SimpleNamespace(sleep=wait, monotonic=time.monotonic)), \
             mock.patch.object(watcher, "process_start_ticks", side_effect=look):
            return watcher.watch(args)

    def record_close_then_stop(self):
        """A full stop that records its intent and stops before it marks any row."""
        with mock.patch.object(DC, "_atomic_registry_replace", side_effect=OSError("close command stopped")), \
             self.assertRaises(OSError):
            CLOSE.request(self.route, self.path, jobs=self.jobs, stop_resources=True)
        self.assertIsNotNone(CLOSE.intent(self.route, self.jobs))

    def assert_leg_watcher_closed(self, meta, summary):
        row = JOIN.exact_attempt_row(self.jobs, meta["attempt_id"])
        self.assertEqual((row.status, row.metadata.get("note")), ("done", CLOSE.NOTE))
        self.assertEqual(json.loads(self.path.with_suffix(".outcome.json").read_text())["state"], "cancelled")
        self.assertIn(DC.process_observation(summary)[2], {"", "Z"})
        self.assertNotIn(self.route["route_id"], self.full_stop_status())

    def test_a_leg_watcher_closes_once_the_ledger_shows_the_close(self):
        # RV-PR1881 2nd 🔴2: the watcher sees the ledger change while no row is marked yet, and the
        # close command stops there. The watcher finishes the close at once, its worker still running.
        (meta, governor, model, summary), = self.full_stop_fixture("unit", "claude", "claude-parent-runtime")

        def worker_ends():
            for process in (governor, model):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        self.assertEqual(self.watch_leg(meta, waits=(self.record_close_then_stop, worker_ends)), 0)
        self.assertEqual(model.wait(timeout=5), -signal.SIGTERM, "the worker ended before the close reached it")
        self.assert_leg_watcher_closed(meta, summary)

    def test_a_lock_failure_on_the_route_ledger_never_stops_a_leg_watcher(self):
        # RV-PR1881 2nd 🔴3: no lock on the route's journal can be taken (ENOLCK). The leg's
        # watcher still finishes the close under the close's own locks; it waits on no one to lead.
        import errno
        (meta, _governor, model, summary), = self.full_stop_fixture("unit", "opencode", "opencode-turn")
        flock = fcntl.flock

        def no_lock_on_the_journal(fd, operation):
            target = Path(os.readlink(f"/proc/self/fd/{fd if isinstance(fd, int) else fd.fileno()}"))
            if (target.name, target.parent.name) == ("journal.jsonl", self.route["route_id"]):
                raise OSError(errno.ENOLCK, "No locks available")
            return flock(fd, operation)
        with mock.patch.object(fcntl, "flock", side_effect=no_lock_on_the_journal):
            self.assertEqual(self.watch_leg(meta, waits=(self.record_close_then_stop,), limit=15), 0)
        self.assertEqual(model.wait(timeout=5), -signal.SIGTERM)
        self.assert_leg_watcher_closed(meta, summary)

    def test_a_leg_watcher_looks_once_more_when_its_worker_ends(self):
        # RV-PR1881 2nd 🔴2: the close is recorded, and the worker ends on its own, right after the
        # watcher last looked. The watcher still finishes that close before it moves on.
        (meta, governor, model, summary), = self.full_stop_fixture("unit", "codex", "codex-native-queue")

        def close_then_worker_ends():
            self.record_close_then_stop()
            for process in (governor, model):
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        self.assertEqual(self.watch_leg(meta, at_end_check=close_then_worker_ends), 0)
        self.assert_leg_watcher_closed(meta, summary)

    def cli_full_stop(self):
        return subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close",
            "--route", self.route["route_id"], "--summary", "fixture only", "--stop-resources"],
            cwd=self.base, capture_output=True, text=True, timeout=60)

    def test_full_stop_never_signals_a_process_that_took_the_recorded_summary_pid(self):
        # RV-PR1881 M3: the summary supervisor is found by its recorded PID and start time only.
        (first, *_rest), _second = list(self.full_stop_fixture("frame", "claude", "claude-parent-runtime"))
        CLOSE._signal(int(first["summary_owner_pid"]), first["summary_owner_pid_start"], signal.SIGKILL)
        for _ in range(250):
            visible, _start, state = DC.process_observation(int(first["summary_owner_pid"]))
            if visible == "missing" or state == "Z":
                break
            time.sleep(0.02)
        bystander = subprocess.Popen([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(120)"],
            start_new_session=True, stdout=subprocess.PIPE, text=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("AGENT_DISPATCH_ATTEMPT")})
        self.processes.append(bystander)
        self.assertEqual(bystander.stdout.readline().strip(), "ready")
        DC.annotate_attempt_row(self.jobs, first["attempt_id"], {"summary_owner_pid": str(bystander.pid)})
        result = self.cli_full_stop()
        self.assertIsNone(bystander.poll(), "an unrelated process holding the recorded summary PID was signalled")
        self.assertEqual(json.loads(result.stdout)["state"], "cancelled", result.stdout + result.stderr)

    def test_full_stop_leaves_a_pass_committed_before_the_close(self):
        # RV-PR1881 M4: only open or person-stopped legs are cancelled; a committed result stands.
        for shape, harness, carrier in (("frame", "claude", "claude-parent-runtime"),
                                        ("unit", "codex", "codex-native-queue")):
            with self.subTest(shape=shape):
                fixture = ParentCloseTest()
                fixture.setUp()
                try:
                    workers = list(fixture.full_stop_fixture(shape, harness, carrier))
                    finished, governor, model, summary = workers[0]
                    for process in (governor, model):
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
                    CLOSE._signal(summary, finished["summary_owner_pid_start"], signal.SIGKILL)
                    self.assertTrue(DC.close_attempt_row_if(fixture.jobs, finished["attempt_id"], "completed",
                        lambda fresh: True, evidence={"failure_class": "pass"}))
                    before = JOIN.exact_attempt_row(fixture.jobs, finished["attempt_id"])
                    result = fixture.cli_full_stop()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    after = JOIN.exact_attempt_row(fixture.jobs, finished["attempt_id"])
                    self.assertEqual(after.raw, before.raw)
                    self.assertFalse(CLOSE.row_requested(after.metadata, fixture.jobs))
                    self.assertEqual(DC._terminal_delivery_receipt(after.metadata)["delivery_classification"],
                                     "success")
                    for meta, *_ in workers[1:]:
                        row = JOIN.exact_attempt_row(fixture.jobs, meta["attempt_id"])
                        self.assertEqual((row.metadata["note"], row.metadata["failure_class"]),
                                         (CLOSE.NOTE, "cancelled"))
                finally:
                    fixture.doCleanups()

    def test_a_settled_full_stop_replays_only_the_attempt_a_recovery_asks_about(self):
        # RV-PR1881 🟡5: every reader of a cancelled row recovers it; once settled, each replays itself.
        import dispatch_completion_join as join_module
        workers = list(self.full_stop_fixture("frame", "codex", "codex-native-queue"))
        result = self.cli_full_stop()
        self.assertEqual(json.loads(result.stdout)["state"], "cancelled", result.stdout + result.stderr)
        registry, outcome = self.jobs.read_bytes(), self.path.with_suffix(".outcome.json").read_bytes()
        deliveries = sorted(str(p.relative_to(self.jobs.parent)) for p in self.jobs.parent.rglob("delivery-*.json"))
        self.assertTrue(deliveries)
        replays = []
        materialize = join_module.materialize_after_terminal_close
        with mock.patch.object(join_module, "materialize_after_terminal_close",
                               side_effect=lambda jobs, aid: replays.append(aid) or materialize(jobs, aid)):
            for meta, *_ in workers:
                row = JOIN.exact_attempt_row(self.jobs, meta["attempt_id"])
                self.assertEqual(CLOSE.recover_attempt(self.jobs, row.metadata)["state"], "cancelled")
            self.assertEqual(replays, [meta["attempt_id"] for meta, *_ in workers])
            replays.clear()
            state = JOIN.current_delivery_state(self.jobs, workers[0][0]["attempt_id"],
                                                parent_attempt_id="fixture-parent")
            self.assertEqual(JOIN.delivery_classification(state), "cancelled")
            self.assertEqual(replays, [workers[0][0]["attempt_id"]])
            replays.clear()
            # The close itself still replays the whole route.
            again = self.cli_full_stop()
        self.assertEqual(json.loads(again.stdout)["state"], "cancelled")
        self.assertEqual(self.jobs.read_bytes(), registry)
        self.assertEqual(self.path.with_suffix(".outcome.json").read_bytes(), outcome)
        self.assertEqual(sorted(str(p.relative_to(self.jobs.parent)) for p in self.jobs.parent.rglob("delivery-*.json")),
                         deliveries)

    def test_a_pending_full_stop_names_the_existing_way_on(self):
        # RV-PR1881 🟡7: the pending answer says what continues it; nothing new is required.
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        resource = self.process("att-owner")
        registry, run = self.resource(resource)
        run["pid_namespace"] = "pid:[foreign-namespace]"
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
        pending = self.cli_full_stop()
        self.assertEqual(pending.returncode, 0, pending.stderr)
        answer = json.loads(pending.stdout)
        self.assertEqual(answer["state"], "termination-pending", answer)
        self.assertIn("run this same close again or that route's resume_command", answer["next_step"])
        self.assertIn(self.route["route_id"], self.full_stop_status())
        run["pid_namespace"] = os.readlink("/proc/self/ns/pid")
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
        settled = json.loads(self.cli_full_stop().stdout)
        self.assertEqual(settled["state"], "cancelled", settled)
        self.assertNotIn("next_step", settled)

    def test_a_pending_close_without_the_flag_names_no_way_on(self):
        # RV-PR1881 2nd 🔴5: without --stop-resources the answer stays as it was; its
        # resume_command would relaunch stopped legs.
        owner = self.process("att-owner")
        elsewhere = "pid:[" + str(int(os.readlink("/proc/self/ns/pid")[5:-1]) + 7) + "]"
        self.row("att-owner", process=owner, pid_observer_ns=elsewhere, pid_ns=elsewhere)
        pending = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close",
            "--route", self.route["route_id"], "--summary", "fixture only"],
            cwd=self.base, capture_output=True, text=True, timeout=60)
        self.assertEqual(pending.returncode, 0, pending.stderr)
        answer = json.loads(pending.stdout)
        self.assertEqual((answer["state"], answer["reason"]), ("termination-pending", CLOSE.NOTE), answer)
        self.assertNotIn("next_step", answer)
        self.assertIsNone(owner.poll())

    def assert_user_stopped(self, name):
        fields, meta = CLOSE._rows(self.jobs)[self.aid(name)]
        self.assertEqual((fields[1], meta.get("note"), meta.get("failure_class")),
                         ("done", "fleet-kill", "cancelled"))
        self.assertEqual(POLICY.committed_outcome(fields[1], meta), "cancelled")
        return meta

    def test_close_naming_one_stage_stops_only_that_attempt(self):
        # 9b5fba: a running worker the parent no longer wants stops alone; the owner, its other
        # worker and the route keep running, and nothing is recorded against the route.
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        target, other = self.process("att-stage-a"), self.process("att-stage-b")
        self.row("att-stage-a", parent="att-owner", process=target, route_file=str(self.path))
        self.row("att-stage-b", parent="att-owner", process=other, route_file=str(self.path))
        command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", self.aid("att-stage-a")]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual((receipt["state"], receipt["stopped_attempts"], receipt["pending_attempts"],
                          receipt["route_closed"]), ("cancelled", [self.aid("att-stage-a")], [], False), receipt)
        target.wait(timeout=5)
        self.assert_user_stopped("att-stage-a")
        self.assertIsNone(owner.poll())
        self.assertIsNone(other.poll())
        rows = CLOSE._rows(self.jobs)
        self.assertEqual({rows[self.aid(n)][0][1] for n in ("att-owner", "att-stage-b")}, {"open"})
        self.assertIsNone(CLOSE.intent(self.route, self.jobs))
        self.assertFalse(self.path.with_suffix(".outcome.json").exists())
        # The same close again reports the settled stop and signals nothing else.
        again = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(again.stdout)["state"], "cancelled", again.stderr)
        self.assertIsNone(owner.poll())

    def test_a_stopped_worker_gets_its_cleanup_receipt_before_its_parent_is_told(self):
        # RV-BC-1179 3·4: a namespace-local row needs its post-exit receipt to read quiescent,
        # and the parent's notice follows the signal, not the row commit.
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        target = self.process("att-stage")
        self.row("att-stage", parent="att-owner", process=target, pid_scope="namespace-local")
        order = []
        import dispatch_completion_join as join_module
        with mock.patch.object(join_module, "materialize_after_terminal_close",
                               side_effect=lambda jobs, aid: order.append(("told", target.poll() is not None))):
            self.assertEqual(CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs)["state"], "cancelled")
        self.assertEqual(order, [("told", True)])
        meta = self.assert_user_stopped("att-stage")
        self.assertTrue(meta.get("cleanup_receipt_digest"), meta)
        self.assertEqual(DC.attempt_process_quiescence(meta, terminal_receipt=True).state, "quiescent")
        self.assertIsNone(owner.poll())

    def test_stopping_one_attempt_needs_its_parent(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        target = self.process("att-stage")
        self.row("att-stage", parent="att-owner", process=target)
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "another-session"}):
            with self.assertRaisesRegex(ValueError, "parent-close-owner-not-owned"):
                CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": self.aid("att-stage")}):
            with self.assertRaisesRegex(ValueError, "parent-close-requires-parent"):
                CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs)
        sibling = self.process("att-sibling")
        self.row("att-sibling", parent="att-owner", process=sibling)
        # A worker carries its parent's session in its environment; it still stops no sibling.
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_CHILD": "1",
                                          "AGENT_DISPATCH_ATTEMPT_ID": self.aid("att-sibling"),
                                          "AGENT_DISPATCH_PARENT_SESSION_ID": "fixture-parent"}):
            with self.assertRaisesRegex(ValueError, "parent-close-requires-parent"):
                CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs)
        self.assertIsNone(target.poll())
        self.assertEqual(CLOSE._rows(self.jobs)[self.aid("att-stage")][0][1], "open")
        # The owner itself may stop its own child; an owner is never stopped this way.
        self.assertIsNone(CLOSE.stop_attempt(self.aid("att-owner"), jobs=self.jobs))
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "another-session",
                                          "AGENT_DISPATCH_ATTEMPT_ID": self.aid("att-owner")}):
            self.assertEqual(CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs)["state"], "cancelled")
        self.assertIsNone(owner.poll())

    def test_closing_a_frame_route_stops_its_running_legs_and_none_is_replaced(self):
        # 3c32b1: the record used to close while the frame leg kept running to its end.
        import route_authority as AUTH
        first, second = self.process("att-frame"), self.process("att-frame-alt")
        self.frame_leg("att-frame", first)
        self.frame_leg("att-frame-alt", second, node="frame-alternative")
        command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        first.wait(timeout=5)
        second.wait(timeout=5)
        self.assertIn("stopped_attempts=", result.stderr)
        self.assertTrue(self.path.with_suffix(".outcome.json").exists())
        rows = {aid: (fields[1], meta) for aid, (fields, meta) in CLOSE._rows(self.jobs).items()}
        for name in ("att-frame", "att-frame-alt"):
            meta = self.assert_user_stopped(name)
            # No carrier or tick relaunches a stopped leg; only the person's next `start` does.
            kind = AUTH._replacement_kind("done", meta, jobs=self.jobs)
            self.assertEqual(kind, "stopped")
            for resume, carrier, state in ((False, True, "not-applicable"), (False, False, "not-applicable"),
                                           (True, False, "launch")):
                decision = AUTH.decide_continuation(
                    action="replacement-progress", jobs=self.jobs, status="done", metadata=meta,
                    facts={"kind": kind, "resume_capacity": resume, "bound_carrier": carrier,
                           "registry_rows": rows})
                self.assertEqual(decision.state, state, (resume, carrier))
            self.assertEqual(DC.attempt_process_quiescence(meta, terminal_receipt=True).state, "quiescent")

    def test_a_frame_route_whose_legs_already_stopped_closes_from_any_session(self):
        # RV-BC-1179 🔴: nothing runs, so nothing needs the parent; the record closes as before.
        leg = self.process("att-frame")
        self.frame_leg("att-frame", leg)
        self.assertEqual(CLOSE.stop_attempt(self.aid("att-frame"), jobs=self.jobs)["state"], "cancelled")
        leg.wait(timeout=5)
        for session in ("another-session", ""):
            with self.subTest(session=session):
                env = {**os.environ, "CODEX_THREAD_ID": session}
                result = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close",
                                         "--route", str(self.path)],
                                        capture_output=True, text=True, timeout=60, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.path.with_suffix(".outcome.json").exists())
                self.assertNotIn("stopped_attempts=", result.stderr)

    def test_route_close_checks_every_running_leg_before_stopping_any(self):
        first, second = self.process("att-frame"), self.process("att-frame-alt")
        self.frame_leg("att-frame", first)
        self.frame_leg("att-frame-alt", second, node="frame-alternative", parent_sid="another-session")
        with self.assertRaisesRegex(ValueError, "parent-close-owner-not-owned"):
            CLOSE.stop_route_legs(self.route, jobs=self.jobs)
        self.assertIsNone(first.poll())
        self.assertIsNone(second.poll())
        self.assertEqual({fields[1] for fields, _meta in CLOSE._rows(self.jobs).values()}, {"open"})

    def test_naming_one_frame_leg_stops_only_that_leg(self):
        first, second = self.process("att-frame"), self.process("att-frame-alt")
        self.frame_leg("att-frame", first)
        self.frame_leg("att-frame-alt", second, node="frame-alternative")
        result = CLOSE.stop_attempt(self.aid("att-frame"), jobs=self.jobs)
        self.assertEqual(result["state"], "cancelled", result)
        # The close CLI explains that its next start relaunches it -- never as next_step.
        self.assertEqual(result["worker_type"], "frame")
        sys.path.insert(0, str(HERE.parent / "tools" / "i18n"))
        import ui_text
        for lang in ("en", "ko"):
            self.assertIn("close", ui_text.text("route.close.stopped_leg_next", lang))
        explained = CLOSE.explain_stop(dict(result), ui_text.translator("en"))
        self.assertIn("runs again the next time this route starts", explained["explanation"])
        self.assertNotIn("next_step", explained)
        for other in ({**result, "state": "terminal"}, {**result, "state": "termination-pending"},
                      {**result, "worker_type": "stage"}):
            self.assertNotIn("explanation", CLOSE.explain_stop(dict(other), ui_text.translator("en")))
        first.wait(timeout=5)
        self.assert_user_stopped("att-frame")
        self.assertIsNone(second.poll())
        self.assertEqual(CLOSE._rows(self.jobs)[self.aid("att-frame-alt")][0][1], "open")
        self.assertFalse(self.path.with_suffix(".outcome.json").exists())

    def test_unreadable_seat_lineage_waits_instead_of_refusing_or_skipping_the_owner(self):
        # Whether this session holds the live owner is unknown: neither "not owned" nor a close
        # that skips the owner. The same close is the way on; nothing is signalled meanwhile.
        import dispatch_seat_handover as handover
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        with mock.patch.object(handover, "_readable_lineage_signature",
                               side_effect=OSError("lineage-directory-changed")):
            with self.assertRaises(DC.DispatchContractError) as waiting:
                self.close()
        self.assertEqual((waiting.exception.reason, waiting.exception.next_action),
                         ("handover-unreadable", "same-command"))
        self.assertIsNone(owner.poll())
        self.assertIsNone(CLOSE.intent(self.route, self.jobs))
        self.assertEqual(self.close()["state"], "cancelled")

    def test_a_dispatched_worker_does_not_close_a_live_owners_route(self):
        # RV-BC-1179 🟡5: a worker inherits its parent's session id; that must not let it
        # close another route's live owner. The parent session still closes it.
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_CHILD": "1",
                                          "AGENT_DISPATCH_ATTEMPT_ID": "att-sibling-worker"}):
            with self.assertRaisesRegex(ValueError, "parent-close-requires-parent"):
                self.close()
        self.assertIsNone(owner.poll())
        self.assertEqual(self.close()["state"], "cancelled")

    def test_an_unrelated_owner_with_a_diverged_lineage_does_not_hold_this_close(self):
        # RV-1151 M1: another route's live owner in the same folder whose parent lineage forked
        # (unknown for as long as the fork stays) is skipped as before; this route still closes.
        import route_authority as AUTH
        import session_tidy as tidy
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        other = self.process("att-other")
        other_meta = self.row("att-other", process=other, parent_sid="forked-parent", parent_harness="codex",
                              owner_route_id="rt-0123456789abcdef", owner_route_hash="sha256:" + "1" * 64,
                              owner_route_file=str(self.base / "other-route.json"))
        for n, target in enumerate(("fork-a", "fork-b")):
            ledger = tidy._ledger_path(tidy.Seat("pane", f"fork-seat-{n}", f"w9:pF{n}"))
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text(json.dumps({"event": "handover", "source": "clear", "from": "forked-parent",
                                          "sid": target, "harness": "codex", "ts": time.time()}) + "\n")
        self.assertIsNone(AUTH.owns(other_meta, "fixture-parent", self.jobs))
        self.assertEqual(self.close()["state"], "cancelled")
        self.assertIsNotNone(owner.poll())
        self.assertIsNone(other.poll())

    def test_confirmed_handover_refuses_old_parent_close_and_allows_successor(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        owner = self.process("att-owner")
        meta = self.row("att-owner", process=owner)
        seat = tidy.Seat("pane", "fixture-successor-seat", "w8:pSuccessor")
        binding = handover.binding_of(self.jobs, meta)
        tidy.atomic_write_json(handover._snapshot_path(seat.key), {
            "schema": handover.SCHEMA,
            "seat": {"kind": "pane", "key": seat.key, "pane": seat.pane},
            "from": {"sid": meta["parent_sid"]}, "bindings": [binding],
        })
        ledger = tidy._ledger_path(seat)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps({"event": "handover", "from": meta["parent_sid"],
            "sid": "successor", "harness": "codex", "ts": time.time(),
            "bindings": [binding]}) + "\n")
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": meta["parent_sid"]}):
            with self.assertRaisesRegex(ValueError, "parent-close-owner-not-owned"):
                self.close()
        self.assertIsNone(owner.poll())
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "successor"}):
            self.assertEqual(self.close()["state"], "cancelled")

    def test_crash_after_journal_intent_fences_late_pass_and_launch(self):
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        self.row("att-next", parent="att-owner")
        original = self.jobs.read_text()
        CLOSE.request(self.route, self.path, jobs=self.jobs)
        self.jobs.write_text(original)  # writer died after intent, before annotations
        self.assertEqual(DC.reconcile_attempt_terminal(self.jobs, self.aid("att-owner"),
            "completed-supervisor", evidence={"failure_class": "pass"}), "cancellation-pending")
        with mock.patch.object(CLOSE.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(DC.DispatchContractError, "cancelled-by-parent"):
                DC.spawn_claimed_attempt(self.jobs, self.aid("att-next"), parent_binding=None, spawn=spawn)
            spawn.assert_not_called()
        self.assertEqual(work_start.start_work(self.route, self.path, self.jobs)["state"], "cancelled")

    def test_unstarted_cancellation_is_uncounted_but_cannot_register_a_new_successor(self):
        import review_round_cap as CAP
        fallback = load("parent_close_no_start_fallback", "stage-dispatch-fallback.py")
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        original = self.row("att-gap", parent="att-owner", route_node="execute")
        CLOSE.request(self.route, self.path, jobs=self.jobs)
        self.assertTrue(DC.close_attempt_row_if(
            self.jobs, original["attempt_id"], CLOSE.NOTE, DC.attempt_row_never_started,
            evidence={"failure_class": "cancelled", "parent_close_settled": "1",
                      "launch_outcome": "never-launched"}))
        fields, metadata = CLOSE._rows(self.jobs)[original["attempt_id"]]
        self.assertTrue(DC.attempt_row_terminal_never_started(fields))
        self.assertEqual(CAP.logical_round_records([(fields, metadata)]), [])
        successor = fallback.retry_proven_unstarted_identity(
            self.jobs, self.route["route_id"], "execute", original["attempt_id"])
        self.assertNotEqual(successor, original["attempt_id"])
        candidate = {**original, "attempt_id": successor}
        row = "\t".join(["now", "open", str(self.base), str(self.base), "gap-successor",
                         ",".join(f"{key}={value}" for key, value in candidate.items())])
        before = self.jobs.read_bytes()
        with self.assertRaisesRegex(DC.DispatchContractError, "cancelled-by-parent"):
            DC.claim_attempt_row(self.jobs, successor, row, launch=True)
        self.assertEqual(self.jobs.read_bytes(), before)
        self.assertIsNone(owner.poll())  # Authority wins even before the owner stops.

    def test_before_first_dispatch_no_registry_means_no_close_intent(self):
        self.jobs.unlink()
        self.assertIsNone(CLOSE.intent(self.route, self.jobs))
        self.assertIsNone(self.close())
        self.assertFalse((self.jobs.parent / "workflow").exists())

    def test_simultaneous_pass_and_cancel_have_one_committed_outcome(self):
        for _ in range(6):
            child = ParentCloseTest()
            child.setUp()
            try:
                child.row("att-owner")
                barrier = threading.Barrier(2)
                results, errors = {}, []
                def run(name, function):
                    try:
                        barrier.wait(timeout=5)
                        results[name] = function()
                    except BaseException as exc:
                        errors.append(exc)
                threads = [threading.Thread(target=run, args=("pass", lambda:
                    DC.reconcile_attempt_terminal(child.jobs, child.aid("att-owner"),
                        "completed-supervisor", evidence={"failure_class": "pass"}))),
                    threading.Thread(target=run, args=("close", child.close))]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                status, meta = CLOSE._rows(child.jobs)[child.aid("att-owner")]
                outcome = POLICY.committed_outcome(status[1], meta)
                self.assertIn(outcome, {"succeeded", "cancelled"})
                self.assertEqual(results["close"] is None, outcome == "succeeded")
                self.assertNotIn("terminal_conflict", meta)
            finally:
                child.doCleanups()

    def test_stop_resources_selects_shared_group_branch_and_leaves_foreign_run(self):
        pidfile = self.base / "resource.pid"
        script = ("import os,time,signal; p=os.fork(); "
            "signal.signal(signal.SIGTERM,signal.SIG_IGN) if not p else None; "
            "open(" + repr(str(pidfile)) + ",'w').write(str(p)) if p else None; "
            "print('ready',flush=True) if p else None; time.sleep(300)")
        owner = self.process("att-owner", script=script)
        self.row("att-owner", process=owner)
        from types import SimpleNamespace
        resource_pid = int(pidfile.read_text())
        _, run = self.resource(SimpleNamespace(pid=resource_pid))
        foreign = self.process("att-foreign")
        result = self.close(stop_resources=True)
        self.assertEqual(result["state"], "cancelled")
        self.assertNotEqual(RR.classify_identity(run)[0], "working")
        self.assertIsNone(foreign.poll())

    def ended_owner_close_fixture(self, **row):
        import artifact_producer as AP
        self.row("att-owner", status="done", **row)
        begun = AP.begin(self.artifacts, route_file=self.path, capability="autopilot-code", intensity="standard")
        output = Path(begun["cycle_dir"]) / "artifacts/plans/fixture/REPORT.md"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("fixture output")
        command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)]
        return AP, begun, output, command

    def cycle_reading(self, AP, begun):
        record = AP.read_cycle_record(self.artifacts, begun["cycle_id"])
        return record["state"], (AP._published_cycle_state(self.artifacts, record)
                                 if record["state"] == "sealed" else None)

    def test_failed_owner_close_with_commit_and_summary_records_parent_acceptance(self):
        from fleet import route_visibility, session_panel

        os.environ["FLEET_NOW_LANG"] = "en"
        AP, begun, _output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        head = "a" * 40
        summary = "Reviewed and accepted the owner's result."
        done = subprocess.run([*command, "--commit", head, "--summary", summary],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        outcome = json.loads(done.stdout)
        self.assertEqual((outcome["head_commit"], outcome["summary"]), (head, summary))
        self.assertIs(outcome["terminal_gate_proven"], False)
        self.assertIn("terminal-gate-unproven", done.stderr)
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        self.assertEqual(ledger.state()["workflow_state"], "CANCELLED")
        label = "Parent accepted (gate unproven)"
        with self.subTest(surface="records"):
            self.assertEqual(outcome.get("reason"), "accepted-by-parent")
            self.assertEqual(ledger.journal()[-1]["evidence"]["reason"], "accepted-by-parent")
            self.assertEqual({node["evidence"]["reason"] for node in ledger.state()["nodes"].values()},
                             {"accepted-by-parent"})
        with self.subTest(surface="supervisor"):
            status = subprocess.run([sys.executable, str(HERE / "workflow-supervisor.py"), "status",
                                     "--route", str(self.path)], capture_output=True, text=True, timeout=60)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn(f"workflow   {label}", status.stdout)
        with self.subTest(surface="route list"):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
                listing = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "status",
                                          "--artifact-root", str(self.artifacts)],
                                         capture_output=True, text=True, timeout=60)
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertIn("부모 수락(gate 미증명)", listing.stdout)
            rows = json.loads(listing.stdout)
            self.assertTrue(rows[0]["closed"])
            self.assertEqual(rows[0].get("close_reason"), "accepted-by-parent")
            self.assertEqual(rows[0].get("close_label"), "부모 수락(gate 미증명)")
        with self.subTest(surface="fleet"):
            fleet = route_visibility.bounded(route_visibility.describe(self.route))
            self.assertIn(label, fleet["card"])
            self.assertEqual(fleet["next"], label)
            self.assertNotEqual(fleet["codes"]["verification"]["gate"], "proven")
            self.assertEqual(session_panel.route_evidence(fleet)["next"], label)
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
                local = route_visibility.bounded(route_visibility.describe(self.route))
                self.assertEqual(local["card"], "부모 수락(gate 미증명)")
                self.assertEqual(session_panel.route_evidence(local)["next"], local["card"])
        entries = ledger.journal()
        again = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual((again.returncode, json.loads(again.stdout)), (0, outcome))
        self.assertEqual(ledger.journal(), entries)

    def test_blocked_owner_close_can_accept_a_summary_alone(self):
        _ap, _begun, _output, command = self.ended_owner_close_fixture(
            note="dead-worker-blocked", failure_class="blocked")
        done = subprocess.run([*command, "--summary", "Accepted partial result."],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        outcome = json.loads(done.stdout)
        self.assertIs(outcome["terminal_gate_proven"], False)
        self.assertEqual(outcome.get("reason"), "accepted-by-parent")

    def test_failed_owner_close_can_accept_a_commit_alone(self):
        _ap, _begun, _output, command = self.ended_owner_close_fixture(
            note="dead-worker-fail", failure_class="fail")
        done = subprocess.run([*command, "--commit", "b" * 40],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        outcome = json.loads(done.stdout)
        self.assertIs(outcome["terminal_gate_proven"], False)
        self.assertEqual(outcome.get("reason"), "accepted-by-parent")

    def test_closing_a_failed_owners_route_seals_its_cycle_abandoned_and_records_the_ledger_cancelled(self):
        # (가) The owner had already ended FAIL: the close found no running owner, so only the record closed and
        # the cycle stayed open. Now the new unproven closure ends both as stopping a running owner does.
        AP, begun, output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        subprocess.run(["git", "init", "-q", str(self.base)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.base), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "--allow-empty", "-qm", "Fixture head"], check=True, capture_output=True)
        first = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr)
        outcome = json.loads(first.stdout)
        self.assertIs(outcome["terminal_gate_proven"], False)
        self.assertTrue(outcome["head_commit"])     # Automatically observed HEAD is not an explicit result.
        self.assertNotIn("reason", outcome)
        self.assertIn("terminal-gate-unproven", first.stderr)
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))
        self.assertEqual(output.read_text(), "fixture output")          # the files stay in the cycle folder
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        state = ledger.state()
        self.assertEqual(state["workflow_state"], "CANCELLED")
        self.assertEqual({row["state"] for row in state["nodes"].values()}, {"CANCELLED"})
        self.assertEqual(ledger.journal()[-1]["evidence"]["reason"], "cancelled-by-parent")
        self.assertNotIn("close_label", ROUTE.route_status(self.artifacts)[0])
        status = subprocess.run([sys.executable, str(HERE / "workflow-supervisor.py"), "status",
                                 "--route", str(self.path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("workflow   CANCELLED", status.stdout)
        self.assertIsNone(CLOSE.intent(self.route, self.jobs))           # no running owner's stop was requested
        # What `start --route` reads before it says `route-closed-unproven` (the scenario runs that start).
        from dispatch_notice_state import closed_outcome
        self.assertIs(closed_outcome(self.path, self.route).get("terminal_gate_proven"), False)
        # (3) The same close again changes nothing: same closure, same cycle, no new ledger entry.
        entries = len(ledger.journal())
        again = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout), outcome)
        self.assertIn("route already closed", again.stderr)
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))
        self.assertEqual(len(ledger.journal()), entries)

    def test_closing_a_route_whose_owner_ended_pass_leaves_its_cycle_to_the_completion(self):
        # (가-2) A PASS whose completion has not proven the gate yet (or a proven close) never seals the cycle
        # abandoned: the completion that follows still consumes the unproven close and seals it completed.
        AP, begun, _output, command = self.ended_owner_close_fixture(note="completed-supervisor",
                                                                     failure_class="pass")
        done = subprocess.run([*command, "--commit", "c" * 40, "--summary", "Owner ended PASS."],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("reason", json.loads(done.stdout))
        self.assertEqual(self.cycle_reading(AP, begun), ("open", None))
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        self.assertNotEqual(ledger.state()["workflow_state"], "CANCELLED")
        self.assertFalse(CLOSE.finish_ended_owner_close(self.route, {"terminal_gate_proven": True}, jobs=self.jobs))

    def test_a_route_with_no_registered_owner_keeps_its_cycle_for_a_later_completion(self):
        # Inline or legacy work closed before its `complete`: its later exact completion may still consume the
        # unproven close and finalize the cycle, so the close does not seal it abandoned.
        import artifact_producer as AP
        begun = AP.begin(self.artifacts, route_file=self.path, capability="autopilot-code", intensity="standard")
        command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)]
        done = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIs(json.loads(done.stdout)["terminal_gate_proven"], False)
        self.assertEqual(self.cycle_reading(AP, begun), ("open", None))

    def test_a_later_turns_failed_close_keeps_the_earlier_turns_complete_ledger(self):
        # A route closed PASS took a later request whose turn ended FAIL: COMPLETE is the earlier turn's record and
        # cannot move to CANCELLED, so it stays; the close still stands and the open cycle is sealed abandoned.
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        for state in WS.completion_transition_path("CREATED", "COMPLETE"):
            ledger.set_workflow_state(state)
        AP, begun, _output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        done = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIs(json.loads(done.stdout)["terminal_gate_proven"], False)
        self.assertEqual(ledger.state()["workflow_state"], "COMPLETE")
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))

    def test_a_busy_lock_leaves_the_closure_standing_and_the_same_close_finishes_it(self):
        # 🔴2: the artifact admission lock held elsewhere made `close` end in a traceback (rc 1, no JSON) with the
        # cycle left open, and a repeated close did nothing. Now the closure stands (rc 0, its JSON), the cycle stays
        # open, the same close run again seals it, and a third close changes nothing.
        AP, begun, _output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        release = self.base / "release-lock"
        holder = subprocess.Popen([sys.executable, "-c",
            "import sys,time; sys.path.insert(0,%r); import artifact_admission as A; from pathlib import Path; "
            "fd=A._acquire_lock(Path(%r), 5); print('held',flush=True)\n"
            "while not Path(%r).exists(): time.sleep(0.05)" % (str(HERE), str(self.artifacts), str(release))],
            stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.processes.append(holder)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        busy = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual(busy.returncode, 0, busy.stderr)
        self.assertNotIn("Traceback", busy.stderr)
        outcome = json.loads(busy.stdout)
        self.assertIs(outcome["terminal_gate_proven"], False)
        self.assertEqual(self.cycle_reading(AP, begun), ("open", None))
        release.write_text("")
        holder.wait(timeout=30)
        again = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout), outcome)
        self.assertIn("route already closed", again.stderr)
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        entries = len(ledger.journal())
        third = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual((third.returncode, json.loads(third.stdout)), (0, outcome))
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))
        self.assertEqual(len(ledger.journal()), entries)

    def test_a_cycle_sealed_before_the_close_is_left_and_the_ledger_untouched(self):
        # Once the cycle is sealed (by another close, or anything that finished it), a close adds nothing: no
        # ledger entry and no second seal.
        import artifact_producer as AP
        self.row("att-owner", status="done", note="dead-worker-fail", failure_class="fail")
        begun = AP.begin(self.artifacts, route_file=self.path, capability="autopilot-code", intensity="standard")
        AP.finalize(self.artifacts, cycle_id=begun["cycle_id"], state="abandoned", abandon_reason="operator-decision")
        self.assertEqual(AP.read_cycle_record(self.artifacts, begun["cycle_id"])["state"], "abandoned")
        command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)]
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        before = ledger.state()["workflow_state"]
        done = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(ledger.state()["workflow_state"], before)
        self.assertNotEqual(before, "CANCELLED")

    def test_concurrent_closes_seal_once_and_write_the_ledger_once(self):
        AP, begun, _output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        procs = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
        outs = [proc.communicate(timeout=120) for proc in procs]
        self.assertEqual([proc.returncode for proc in procs], [0, 0, 0], [err[-400:] for _out, err in outs])
        self.assertEqual(len({out for out, _err in outs}), 1)                 # one closure, printed three times
        self.assertEqual(sum("route already closed" in err for _out, err in outs), 2)
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        self.assertEqual(sum(1 for e in ledger.journal() if e.get("workflow_state") == "CANCELLED"), 1)

    def settled_case(self, status, **row):
        AP, begun, _output, command = self.ended_owner_close_fixture(**row) if status == "done" else (None,) * 4
        if status != "done":
            import artifact_producer as AP
            self.row("att-owner", status=status, **row)
            begun = AP.begin(self.artifacts, route_file=self.path, capability="autopilot-code", intensity="standard")
            output = Path(begun["cycle_dir"]) / "artifacts/plans/fixture/REPORT.md"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text("fixture output")
            command = [sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)]
        done = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return self.cycle_reading(AP, begun)

    def test_a_row_no_outcome_reads_from_is_not_sealed(self):
        # Check 1: a row closes with its note and verdict in one write; an empty note is no committed end, and
        # whatever it may still become (a PASS among them) is left to its settlement.
        self.assertEqual(self.settled_case("done", note="", failure_class=""), ("open", None))

    def test_a_terminal_conflict_under_review_is_not_sealed(self):
        # A FAIL a later PASS contradicts waits for its review; the review may settle it as the route's PASS.
        conflicts = base64.b64encode(json.dumps(
            {"c1": {"note": "completed-supervisor", "failure_class": "pass"}}).encode()).decode()
        self.assertEqual(self.settled_case("done", note="dead-worker-fail", failure_class="fail",
                                           terminal_conflict="1", terminal_conflicts_b64=conflicts), ("open", None))

    def test_a_stopped_owner_is_sealed_abandoned(self):
        self.assertEqual(self.settled_case("killed", note="fleet-kill", failure_class="cancelled"),
                         ("sealed", "abandoned"))

    def continuation_sharing_the_cycle(self, b_owner):
        """A continuation B of this route A writes into A's open cycle; B's owner ended as `b_owner` says and B's
        closure landed unproven (B's own close)."""
        first = self.route["nodes"][0]["id"]
        cont = ROUTE.build_continuation_route(self.route, resume_from_node=first, requested_boundary=first,
                                              reason="fixture", artifact_root=self.artifacts)
        cpath = ROUTE.canonical_route_path(self.artifacts, cont["route_id"])
        ROUTE.publish_continuation_route(cont, self.route, cpath)
        self.row("att-owner-b", status="done", owner_route_file=str(cpath), owner_route_id=cont["route_id"],
                 owner_route_hash=cont["route_hash"], **b_owner)
        b_close = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(cpath)],
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(b_close.returncode, 0, b_close.stderr)
        self.assertIs(json.loads(b_close.stdout)["terminal_gate_proven"], False)
        return cont

    def test_a_cycle_a_passing_continuation_shares_is_left_to_that_continuation(self):
        # 🟡1 (review round 2): B's owner ended PASS and its completion has not proven B's closure yet. A is not the
        # leaf of the cycle, so neither A's first close nor A's close run again seals it.
        AP, begun, output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        cont = self.continuation_sharing_the_cycle(dict(note="completed-supervisor", failure_class="pass"))
        self.assertEqual(AP.route_cycle_for(self.artifacts, cont)["cycle_id"], begun["cycle_id"])
        self.assertEqual(self.cycle_reading(AP, begun), ("open", None))     # B's own close left it, as before
        for _ in range(2):
            done = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(self.cycle_reading(AP, begun), ("open", None))
        self.assertEqual(output.read_text(), "fixture output")

    def test_a_close_run_again_after_a_busy_lock_leaves_a_cycle_a_passing_continuation_shares(self):
        AP, begun, _output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        release = self.base / "release-lock"
        holder = subprocess.Popen([sys.executable, "-c",
            "import sys,time; sys.path.insert(0,%r); import artifact_admission as A; from pathlib import Path; "
            "fd=A._acquire_lock(Path(%r), 5); print('held',flush=True)\n"
            "while not Path(%r).exists(): time.sleep(0.05)" % (str(HERE), str(self.artifacts), str(release))],
            stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.processes.append(holder)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        busy = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual(busy.returncode, 0, busy.stderr)
        release.write_text("")
        holder.wait(timeout=30)
        self.assertEqual(self.cycle_reading(AP, begun), ("open", None))
        self.continuation_sharing_the_cycle(dict(note="completed-supervisor", failure_class="pass"))
        again = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.cycle_reading(AP, begun), ("open", None))

    def test_a_failed_continuation_seals_the_cycle_it_shares_with_its_own_close(self):
        # B is the leaf and its owner ended FAIL: B's close seals the shared cycle as before; A's close adds nothing.
        AP, begun, _output, command = self.ended_owner_close_fixture(note="dead-worker-fail", failure_class="fail")
        self.continuation_sharing_the_cycle(dict(note="dead-worker-fail", failure_class="fail"))
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))
        done = subprocess.run(command, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.cycle_reading(AP, begun), ("sealed", "abandoned"))

    def owners_in_order(self, first, last):
        import artifact_producer as AP
        self.row("att-owner-a", status="done", **first)
        self.row("att-owner-b", status="done", **last)
        begun = AP.begin(self.artifacts, route_file=self.path, capability="autopilot-code", intensity="standard")
        output = Path(begun["cycle_dir"]) / "artifacts/plans/fixture/REPORT.md"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("fixture output")
        done = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close", "--route", str(self.path)],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return self.cycle_reading(AP, begun)

    def test_the_latest_owner_decides_an_earlier_fail_then_a_pass_keeps_the_cycle(self):
        # 🟡4: a FAIL answered by a replacement owner that ended PASS (its completion still settling).
        self.assertEqual(self.owners_in_order(dict(note="dead-worker-fail", failure_class="fail"),
                                              dict(note="completed-supervisor", failure_class="pass")), ("open", None))

    def test_the_latest_owner_decides_an_earlier_pass_then_a_fail_is_sealed(self):
        # A later turn (or replacement) ended FAIL after an earlier PASS: the latest end is the route's.
        self.assertEqual(self.owners_in_order(dict(note="completed-supervisor", failure_class="pass"),
                                              dict(note="dead-worker-fail", failure_class="fail")),
                         ("sealed", "abandoned"))

    def test_close_finalizes_existing_cycle_and_deleted_output_is_replayable(self):
        import artifact_producer as AP
        owner = self.process("att-owner")
        self.row("att-owner", process=owner)
        begun = AP.begin(self.artifacts, route_file=self.path, capability="autopilot-code", intensity="standard")
        output = Path(begun["cycle_dir"]) / "artifacts/plans/fixture/REPORT.md"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("fixture output")
        result = self.close()
        self.assertEqual(result["state"], "cancelled")
        record = AP.read_cycle_record(self.artifacts, begun["cycle_id"])
        self.assertEqual(record["state"], "sealed")
        self.assertEqual(AP._published_cycle_state(self.artifacts, record), "abandoned")
        self.assertEqual(output.read_text(), "fixture output")
        shutil.rmtree(Path(begun["cycle_dir"]))
        self.path.with_suffix(".outcome.json").unlink()
        with mock.patch.object(CLOSE, "_agent_processes", side_effect=AssertionError("already settled")):
            self.assertEqual(self.close(), result)

    def test_simultaneous_close_reuses_one_cancelled_result(self):
        self.row("att-owner")
        barrier = threading.Barrier(2)
        results, errors = [], []
        def close():
            try:
                barrier.wait(timeout=5)
                results.append(self.close())
            except BaseException as exc:
                errors.append(exc)
        threads = [threading.Thread(target=close) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        ledger = WS.WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        self.assertEqual(sum("parent_close_result" in (e.get("evidence") or {}) for e in ledger.journal()), 1)

    def test_compute_stop_uses_exact_route_attempt_and_original_configuration(self):
        from types import SimpleNamespace
        self.row("att-owner")
        run_root = self.base / "compute-runs"
        for rid, aid, path in (("own-run", self.aid("att-owner"), str(self.path)),
                               ("foreign-run", "foreign-attempt", str(self.path)),
                               ("other-route", self.aid("att-owner"), "/foreign/route.json")):
            directory = run_root / rid
            directory.mkdir(parents=True)
            (directory / "meta.json").write_text(json.dumps({"provenance": {
                "attempt_id": aid, "route": {"route_id": self.route["route_id"], "route_file": path}}}))
        stopped = []
        compute = SimpleNamespace(ConfigError=ValueError, load_config=lambda: {"run_root": run_root},
            _namespace_self=lambda config: None,
            config_path=lambda: self.base / "original-config.yaml", _run_state=lambda config, rid:
                {"stop_reason": "parent" if rid in stopped else None,
                 "state": "finished" if rid in stopped else "running"})
        actual_run = subprocess.run
        def stop(command, **kwargs):
            if len(command) < 2 or Path(command[1]).name != "compute-hosts.py":
                return actual_run(command, **kwargs)
            self.assertEqual(command[-2:], ["stop", "own-run"])
            self.assertEqual(kwargs["env"]["COMPUTE_HOSTS_CONFIG"], str(self.base / "original-config.yaml"))
            stopped.append(command[-1])
            return SimpleNamespace(returncode=0)
        with mock.patch.object(CLOSE, "_compute", return_value=compute), \
             mock.patch.object(CLOSE.subprocess, "run", side_effect=stop):
            result = self.close(stop_resources=True)
        self.assertEqual(stopped, ["own-run"])
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual([r["run_id"] for r in result["resources"]], ["own-run"])

    def test_linked_resources_skips_run_root_on_namespace_self_host(self):
        from types import SimpleNamespace
        run_root = self.base / "compute-runs"
        run_root.mkdir()
        run_id = "linked-run"
        run_dir = run_root / run_id
        run_dir.mkdir()
        (run_dir / "meta.json").write_text(json.dumps({"provenance": {
            "attempt_id": self.aid("att-owner"),
            "route": {"route_id": self.route["route_id"], "route_file": str(self.path.resolve())},
            "node": self.route["nodes"][0]["id"]}}))
        compute = CLOSE._compute()
        compute.config_path = lambda: self.base / "compute-hosts.yaml"
        compute._run_state = lambda config, rid: {"stop_reason": None, "state": "running"}

        class UnreadableRunRoot:
            def glob(self, pattern):
                raise AssertionError("namespace self host must not read run_root")

        self_config = {"run_root": UnreadableRunRoot(), "hosts": {
            "local": {"ssh_host": "local", "path_namespace": {"/mnt/shared": "/mnt/shared"}}}}
        compute.load_config = lambda: self_config
        with mock.patch.object(CLOSE, "_compute", return_value=compute):
            self.assertEqual(CLOSE.linked_resources(self.route, self.path, self.jobs,
                {self.aid("att-owner")}), [])

        normal_config = {"run_root": run_root, "hosts": {
            "remote": {"ssh_host": "compute.example"}}}
        compute.load_config = lambda: normal_config
        with mock.patch.object(CLOSE, "_compute", return_value=compute):
            resources = CLOSE.linked_resources(self.route, self.path, self.jobs,
                {self.aid("att-owner")})
        self.assertEqual([resource["run_id"] for resource in resources], [run_id])

    # --- the run records (`compute-hosts`) grow forever: a close reads what it needs, outside the lock ---

    def _run_records(self, **runs):
        """A real inventory over a temporary run root; ``name=(attempt, route_file)`` per record,
        ``__`` in a name standing for ``-``."""
        root = self.base / "compute-runs"
        root.mkdir(exist_ok=True)
        config = self.base / "compute-hosts.yaml"
        config.write_text(f"schema_version: 1\nrun_root: {root}\nhosts:\n  gpu:\n    ssh_host: 203.0.113.7\n")
        os.environ["COMPUTE_HOSTS_CONFIG"] = str(config)
        for name, (attempt, route_file) in runs.items():
            (root / name.replace("__", "-")).mkdir()
            (root / name.replace("__", "-") / "meta.json").write_text(json.dumps({"provenance": {
                "attempt_id": attempt, "route": {"route_id": self.route["route_id"], "route_file": route_file}}}))
        return root

    @contextlib.contextmanager
    def _opened(self, root):
        """Names of the records opened inside the block."""
        names, actual = set(), Path.open
        def opened(path, *args, **kwargs):
            if root in path.parents:
                names.add(path.relative_to(root).parts[0])
            return actual(path, *args, **kwargs)
        with mock.patch.object(Path, "open", opened):
            yield names

    def _refused_without_a_record(self, root, *calls):
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "another-session"}), self._opened(root) as names:
            for call in calls:
                with self.assertRaisesRegex(ValueError, "parent-close-owner-not-owned"):
                    call()
        self.assertEqual(names, set())

    def test_a_refused_close_opens_no_run_record(self):
        self.row("att-owner")
        stage = self.process("att-stage")
        # A run the worker started on this server carries the worker's tag too.
        payload = self.process("att-stage", env={"HEARTING_COMPUTE_RUN_ID": "own-run"})
        self.row("att-stage", parent="att-owner", process=stage)
        root = self._run_records(own__run=(self.aid("att-stage"), str(self.path)),
                                 other__run=("att-other", "/other/route.json"))
        self._refused_without_a_record(
            root, lambda: CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs),
            lambda: self.close(stop_resources=True))
        self.assertIsNone(CLOSE.intent(self.route, self.jobs))
        self.assertIsNone(stage.poll()); self.assertIsNone(payload.poll())

    def test_a_stop_cut_short_is_refused_without_a_record_and_settles_once_only_a_run_is_left(self):
        # The stop was recorded, then its process ended before the attempt's own did.
        stopped = {"note": "fleet-kill", "failure_class": "cancelled"}
        stage, leg = self.process("att-stage"), self.process("att-frame")
        payload = self.process("att-stage", env={"HEARTING_COMPUTE_RUN_ID": "own-run"})
        leg_payload = self.process("att-frame", env={"HEARTING_COMPUTE_RUN_ID": "own-run"})
        self.row("att-owner")
        self.row("att-stage", parent="att-owner", process=stage, status="done", **stopped)
        self.frame_leg("att-frame", leg, **stopped)
        lines = self.jobs.read_text().splitlines()
        self.jobs.write_text("\n".join([*lines[:-1], lines[-1].replace("\topen\t", "\tdone\t", 1)]) + "\n")
        root = self._run_records(own__run=(self.aid("att-stage"), str(self.path)))
        self._refused_without_a_record(
            root, lambda: CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs),
            lambda: CLOSE.stop_route_legs(self.route, jobs=self.jobs))
        for process in (stage, leg):
            self.assertIsNone(process.poll())
            process.kill(); process.wait(timeout=5)
        # What is left is a recorded run, not the attempt's: nothing to stop, so any session settles it.
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "another-session"}):
            self.assertEqual(CLOSE.stop_attempt(self.aid("att-stage"), jobs=self.jobs)["state"], "cancelled")
            self.assertIsNone(CLOSE.stop_route_legs(self.route, jobs=self.jobs))
        self.assertIsNone(payload.poll()); self.assertIsNone(leg_payload.poll())

    def test_run_records_are_read_while_the_registry_lock_is_free(self):
        self.row("att-owner")
        root = self._run_records(own__run=(self.aid("att-owner"), str(self.path)),
                                 other__run=("att-other", "/other/route.json"))
        held, actual, one_probe = [], Path.open, threading.Lock()
        def opened(path, *args, **kwargs):
            if root in path.parents or path.name == "resource-registry.json":
                with one_probe, open(str(self.jobs) + ".lock", "a") as probe:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        held.append(path.name)
            return actual(path, *args, **kwargs)
        registry = self.base / "resource-registry.json"
        registry.write_text(json.dumps({"runs": {"other-task": {"run_id": "other-task", "status": "running"},
                                                 "ended-task": {"run_id": "ended-task", "status": "succeeded"}}}))
        with mock.patch.object(Path, "open", opened), \
             mock.patch.object(RR, "indexed_paths", return_value=([registry], [])):
            result = self.close()
        self.assertEqual(held, [])
        self.assertEqual([r["run_id"] for r in result["resources"]], ["own-run"])
        # The intent keeps what this route holds and what still runs, not every record there is.
        value = CLOSE.intent(self.route, self.jobs)
        self.assertEqual([r["run_id"] for r in value["resources"]], ["own-run"])
        self.assertEqual([r["run_id"] for r in value["protected_resources"]], ["other-task"])

    def test_a_run_named_by_a_server_whose_clock_is_far_behind_is_found(self):
        # The folder time is the launching server's; the attempt's is this server's.
        owner = self.row("att-owner")["attempt_id"]      # registered 2026-10-08
        self._run_records(gpu__20260905__195900__launch=(owner, str(self.path)), unnamed=(owner, str(self.path)),
                          gpu__20261009__030000=("att-other", str(self.path)))
        found = CLOSE.linked_resources(self.route, self.path, self.jobs, {owner})
        self.assertEqual({r["run_id"] for r in found}, {"gpu-20260905-195900-launch", "unnamed"})

    def test_another_tasks_unreadable_record_neither_hides_a_run_nor_blocks_the_close(self):
        self.row("att-owner")
        root = self._run_records(own__run=(self.aid("att-owner"), str(self.path)),
                                 broken__run=("att-other", "/other/route.json"))
        (root / "torn-run").mkdir(); (root / "torn-run" / "meta.json").write_text("{")
        actual = Path.open
        def broken(path, *args, **kwargs):
            if path == root / "broken-run" / "meta.json":
                raise OSError(5, "Input/output error")
            return actual(path, *args, **kwargs)
        with mock.patch.object(Path, "open", broken):
            result = self.close()
        self.assertEqual((result["state"], [r["run_id"] for r in result["resources"]]), ("cancelled", ["own-run"]))

    def test_a_run_folder_that_cannot_be_listed_is_not_an_empty_one(self):
        self.row("att-owner")
        root = self._run_records(own__run=(self.aid("att-owner"), str(self.path)))
        def stale(actual):
            def call(path=".", *args):
                if str(path) == str(root):
                    raise OSError(errno.ESTALE, os.strerror(errno.ESTALE))
                return actual(path, *args)
            return call
        with mock.patch.object(os, "listdir", stale(os.listdir)), mock.patch.object(os, "scandir", stale(os.scandir)):
            with self.assertRaises(OSError):
                self.close(stop_resources=True)
        # Nothing was recorded as closed, so the same close finds the run once the folder answers.
        self.assertIsNone(CLOSE.intent(self.route, self.jobs))
        self.assertEqual([r["run_id"] for r in self.close()["resources"]], ["own-run"])

    def test_a_process_with_a_run_id_is_never_stopped_even_while_its_folder_is_out_of_sight(self):
        agent = self.process("att-owner")
        meta = self.row("att-owner", process=agent)
        other = self.process("att-owner", env={"HEARTING_COMPUTE_RUN_ID": "other-run"})
        unrecorded = self.process("att-owner", env={"HEARTING_COMPUTE_RUN_ID": "never-recorded"})
        cleared = self.process("att-owner", env={"HEARTING_COMPUTE_RUN_ID": ""})  # no run at all
        root = self._run_records(other__run=("att-other", "/other/route.json"))
        value = CLOSE.request(self.route, self.path, jobs=self.jobs, stop_resources=True)
        shutil.move(root / "other-run", self.base / "out-of-sight")
        known = CLOSE.known_resources(self.route, self.path, self.jobs, {meta["attempt_id"]})
        agents, observed = CLOSE._agent_processes(meta, known)
        self.assertEqual(({pid for pid, _ in agents}, observed), ({agent.pid, cleared.pid}, True))
        self.assertEqual(CLOSE.continue_close(value, jobs=self.jobs)["state"], "cancelled")
        self.assertIsNotNone(agent.wait(timeout=5)); self.assertIsNotNone(cleared.wait(timeout=5))
        self.assertIsNone(other.poll()); self.assertIsNone(unrecorded.poll())

    def test_an_earlier_attempts_unreadable_state_does_not_block_the_close(self):
        # Same route, another attempt: its record is read, its state is nobody's question here.
        self.row("att-owner")
        root = self._run_records(own__run=(self.aid("att-owner"), str(self.path)),
                                 past__run=("att-past", str(self.path)))
        actual = Path.stat
        def broken(path, *args, **kwargs):
            if path == root / "past-run" / "exit_code":
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return actual(path, *args, **kwargs)
        with mock.patch.object(Path, "stat", broken):
            result = self.close()
        self.assertEqual((result["state"], [r["run_id"] for r in result["resources"]]), ("cancelled", ["own-run"]))

    def test_every_protected_run_is_answered_from_one_process_walk(self):
        registry = str(self.base / "registry.json")
        payload = self.process("att-elsewhere", env={"HEARTING_RESOURCE_RUN_ID": "tagged",
                                                     "HEARTING_RESOURCE_REGISTRY": registry})
        start = DC.process_observation(payload.pid)[1]
        rows = [{"kind": "resource", "run_id": rid, "registry": registry,
                 "row": {"run_id": rid, "_registry": registry, "pid": pid, "starttime": start}}
                for rid, pid in (("tagged", 0), ("rooted", payload.pid), *((f"ended-{n}", 0) for n in range(8)))]
        with mock.patch.object(CLOSE, "_own_processes", side_effect=CLOSE._own_processes) as walks:
            self.assertEqual(CLOSE._protected(rows), {(payload.pid, start)})
            self.assertEqual(walks.call_count, 1)
            self.assertEqual({rid: pairs for rid, pairs in CLOSE.resource_branches(rows).items() if pairs},
                             {"tagged": [(payload.pid, start)], "rooted": [(payload.pid, start)]})
            self.assertEqual(walks.call_count, 2)

    def test_existing_orphan_observer_finishes_interrupted_close_without_parent_recovery(self):
        owner = self.process("att-owner")
        metadata = self.row("att-owner", process=owner)
        with mock.patch.object(CLOSE, "_agent_processes", return_value=([], False)):
            self.assertEqual(self.close()["state"], "termination-pending")
        observer = subprocess.Popen([sys.executable, str(HERE / "dispatch-orphan-watch.py"),
            "--jobs", str(self.jobs), "--agent-home", str(HERE.parent),
            "--attempt-id", self.aid("att-owner"), "--pid", str(owner.pid),
            "--pid-start", metadata["pid_start"], "--interval", "0.02"],
            start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.processes.append(observer)
        stdout, stderr = observer.communicate(timeout=15)
        self.assertEqual(observer.returncode, 0, stdout + stderr)
        self.assertEqual(owner.wait(timeout=2), -signal.SIGTERM)
        self.assertEqual(self.close()["state"], "cancelled")

    # --- parent-close attempt row: unit leg OPEN row and owner pending matrix ---
    # Scene U (s2a backlog): a parent's default `capability-route.py close` of a unit
    # route wrote only the unproven sidecar and left the leg's registry row `open`
    # with no parent_close_requested marker, because request() collected legs only
    # under --stop-resources. The OPEN finishes_route unit leg must settle through
    # the same parent-close controller as an owner row.

    def _unit_route(self):
        self.path.unlink()
        self.route = ROUTE.compose_route(capability=None, capability_mode=None, shape=None,
            graph=None, slug="parent-close-unit", cwd=self.base, artifact_root=self.artifacts,
            unit="qa/code-review", spec_read="fixture", unassigned=True,
            registered_headless_evidence={"candidates": [{
                "harness": "codex", "surface": "registered-headless", "transport": "headless",
                "status": "supported", "probe_source": "fixture", "probe_time": "2026-10-08T00:00:00Z"}]})
        self.path = self.path.with_name(self.route["route_id"] + ".json")
        self.path.write_text(json.dumps(self.route))

    def _unit_leg(self, name="att-unit-leg", *, status="open", **extra):
        aid = self.aid(name)
        meta = {"attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
                "execution_surface": "registered-headless", "fallback_hop": "same-harness-headless",
                "registered_worker": "1", "attempt_id": aid, "harness": "codex", "worker_type": "stage",
                "unit": "qa/code-review", "capability": "unit", "workflow_completion": "runtime-v1",
                "parent_sid": "fixture-parent", "route_id": self.route["route_id"],
                "route_hash": self.route["route_hash"], "route_file": str(self.path),
                "route_node": "unit"}
        meta.update(extra)
        DC.validate_attempt_metadata(meta)
        with self.jobs.open("a") as handle:
            handle.write("\t".join(["2026-10-08T00:00:00Z", status, str(self.base), str(self.base), aid,
                                    ",".join(k + "=" + str(v) for k, v in meta.items())]) + "\n")
        return meta

    def _cli_close(self, env_extra=None):
        return subprocess.run([sys.executable, str(HERE / "capability-route.py"), "close",
                               "--route", str(self.path)],
                              cwd=self.base, capture_output=True, text=True, timeout=120,
                              env={**os.environ, **(env_extra or {})})

    def _dead_identity(self, name):
        proc = self.process(name)
        identity = DC.process_launch_identity(proc.pid)
        proc.terminate()
        proc.wait(timeout=5)
        return identity

    def test_default_close_settles_an_open_unit_leg_row(self):
        self._unit_route()
        leg = self._unit_leg(launch_claimed="0")
        done = self._cli_close()
        self.assertEqual(done.returncode, 0, done.stderr)
        outcome = json.loads(done.stdout)
        self.assertEqual(outcome["state"], "cancelled", outcome)
        self.assertFalse(outcome["terminal_gate_proven"])
        fields, meta = CLOSE._rows(self.jobs)[leg["attempt_id"]]
        self.assertEqual(fields[1], "done")
        self.assertEqual(meta["note"], CLOSE.NOTE)
        self.assertEqual(meta["failure_class"], "cancelled")
        self.assertEqual(meta["parent_close_requested"], "1")
        self.assertEqual(meta["parent_close_settled"], "1")
        intent = CLOSE.intent(self.route, self.jobs)
        self.assertIsNotNone(intent)
        self.assertFalse(intent["stop_resources"])
        sidecar = self.path.with_suffix(".outcome.json")
        self.assertTrue(sidecar.exists())
        self.assertFalse(json.loads(sidecar.read_text())["terminal_gate_proven"])
        # Scene C pin: a later direct runtime close_route is refused at the intent
        # gate as cancelled-by-parent (not route-close-outcome-conflict); the
        # settled parent-close sidecar bytes stand.
        raw = sidecar.read_bytes()
        with self.assertRaisesRegex(ValueError, "cancelled-by-parent"):
            ROUTE.close_route(self.route, self.path, jobs=self.jobs)
        self.assertEqual(sidecar.read_bytes(), raw)

    def test_default_close_terms_a_running_unit_leg_and_preserves_its_resource(self):
        self._unit_route()
        governor = self.process("att-unit-leg")
        leg = self._unit_leg(**DC.process_launch_identity(governor.pid),
                             launch_claimed="1", launch_started="1")
        resource_proc = self.process("att-unit-leg")
        self.resource(resource_proc, aid="att-unit-leg")
        done = self._cli_close()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNotNone(governor.wait(timeout=5))
        self.assertIsNone(resource_proc.poll())
        _fields, meta = CLOSE._rows(self.jobs)[leg["attempt_id"]]
        self.assertEqual((meta["note"], meta["parent_close_settled"]), (CLOSE.NOTE, "1"))
        self.assertFalse(CLOSE.intent(self.route, self.jobs)["stop_resources"])

    def test_default_close_by_another_session_leaves_a_stopped_unit_leg(self):
        # A settled user-stopped leg needs no parent on a default close: collection
        # of stopped legs stays --stop-resources-only, so no stopper check fires.
        self._unit_route()
        leg = self._unit_leg(status="killed", note=CLOSE.STOP_NOTE, failure_class="cancelled",
                             launch_claimed="0")
        done = self._cli_close(env_extra={"CODEX_THREAD_ID": "a-third-session"})
        self.assertEqual(done.returncode, 0, done.stderr)
        fields, meta = CLOSE._rows(self.jobs)[leg["attempt_id"]]
        self.assertEqual(fields[1], "killed")
        self.assertEqual(meta["note"], CLOSE.STOP_NOTE)
        self.assertNotIn("parent_close_requested", meta)
        self.assertFalse(json.loads(self.path.with_suffix(".outcome.json").read_text())
                         ["terminal_gate_proven"])

    def assert_host_dependent_tag_walk(self, tagged):
        # Without a pid identity the walk scans every process of this UID, so its
        # result is a fact about the host: a same-UID process whose environment is
        # denied (a sandbox in its own user namespace) makes it unverifiable, a clean
        # CI runner makes it empty. The close stays pending either way (asserted above).
        self.assertIn(tagged.state, ("empty", "unverifiable"))
        if tagged.state == "unverifiable":
            self.assertTrue(str(tagged.reason).startswith("procfs-environ:"), tagged.reason)

    def test_owner_pending_matrix_classification(self):
        # Phase 1.2 matrix, measured through _classify_agent_processes plus the
        # dispatch_contract probes it combines. Full meta per variant is in row().
        meta1 = self.row("att-m1", **self._dead_identity("att-m1"),
                         launch_claimed="1", launch_started="1")
        self.assertEqual(CLOSE._classify_agent_processes(meta1, []), ([], True, {}))
        self.assertEqual(DC.attempt_process_quiescence(meta1).state, "quiescent")

        meta2 = self.row("att-m2", **self._dead_identity("att-m2"),
                         launch_claimed="1", launch_started="1", pid_scope="namespace-local")
        self.assertEqual(CLOSE._classify_agent_processes(meta2, []), ([], True, {}))

        meta3 = self.row("att-m3")
        self.assertEqual(CLOSE._classify_agent_processes(meta3, []), ([], True, {}))

        live = self.process("att-m4")
        meta4 = self.row("att-m4", process=live)
        agents, observed, _preserved = CLOSE._classify_agent_processes(meta4, [])
        self.assertEqual(agents, [(live.pid, meta4["pid_start"])])
        self.assertTrue(observed)
        live.terminate(); live.wait(timeout=5)

        foreign = self._dead_identity("att-m5")
        foreign.update(pid_observer_ns="pid:[999999999]", pid_ns="pid:[999999999]",
                       pid_scope="host-visible")
        meta5 = self.row("att-m5", **foreign, launch_claimed="1", launch_started="1")
        _agents, observed, _preserved = CLOSE._classify_agent_processes(meta5, [])
        self.assertFalse(observed)  # namespace authority is not widened by the close fix
        tagged = DC.attempt_tagged_descendants(meta5)
        self.assertEqual((tagged.state, tagged.reason), ("unverifiable", "observer-namespace-mismatch"))
        self.assertFalse(DC.attempt_scan_namespace_authority(meta5))
        self.assertEqual(DC.attempt_process_quiescence(meta5).state, "unverifiable")

        meta6 = self.row("att-m6", launch_claimed="1", launch_started="1")
        _agents, observed, _preserved = CLOSE._classify_agent_processes(meta6, [])
        self.assertFalse(observed)  # claimed but no pid identity: fail-closed pending
        quiescence6 = DC.attempt_process_quiescence(meta6)
        self.assertEqual((quiescence6.state, quiescence6.reason),
                         ("unverifiable", "process-identity-missing"))
        self.assert_host_dependent_tag_walk(DC.attempt_tagged_descendants(meta6))

        no_start = self._dead_identity("att-m6b")
        no_start.pop("pid_start", None)
        meta6b = self.row("att-m6b", **no_start, launch_claimed="1", launch_started="1")
        _agents, observed, _preserved = CLOSE._classify_agent_processes(meta6b, [])
        self.assertFalse(observed)
        self.assertEqual(DC.attempt_process_quiescence(meta6b).reason, "process-identity-invalid")
        self.assert_host_dependent_tag_walk(DC.attempt_tagged_descendants(meta6b))

        tagged_proc = self.process("att-m7")
        meta7 = self.row("att-m7", **self._dead_identity("att-m7"),
                         launch_claimed="1", launch_started="1")
        agents, observed, _preserved = CLOSE._classify_agent_processes(meta7, [])
        self.assertEqual(agents, [(tagged_proc.pid, DC.process_start_ticks(tagged_proc.pid))])
        self.assertTrue(observed)  # a live tagged descendant keeps the close pending
        tagged_proc.terminate(); tagged_proc.wait(timeout=5)

    def test_parent_close_stays_pending_when_tagged_scan_is_unverifiable(self):
        # Fail-closed regression: a leader that is definitively gone does NOT
        # settle the row while the tagged-descendant walk is unverifiable for a
        # denied-environment (procfs-environ) reason. A live setsid descendant
        # whose environ is denied is observationally identical to an unrelated
        # denied process, so "no tagged descendant found" cannot be proven from
        # "the walk was refused" — the row stays pending for a later recover
        # once the descendant is gone, instead of being sealed
        # cancelled-by-parent while the descendant may still write.
        self.row("att-owner", **self._dead_identity("att-owner"),
                 launch_claimed="1", launch_started="1")
        unverifiable = DC.ProcessGroupObservation(
            "unverifiable", (), "procfs-environ:999999:same-uid-unobservable")
        with mock.patch.object(DC, "attempt_tagged_descendants", return_value=unverifiable):
            result = self.close()
        self.assertEqual(result["state"], "termination-pending", result)
        fields, meta = CLOSE._rows(self.jobs)[self.aid("att-owner")]
        self.assertEqual(fields[1], "open")
        self.assertEqual(meta["parent_close_requested"], "1")
        self.assertNotIn("parent_close_settled", meta)
        self.assertNotIn("note", meta)

    def test_default_close_leaves_an_unidentified_open_unit_leg_pending(self):
        # Matrix shape ⑥ on a unit leg: launch claimed, no pid identity. The
        # default close records the intent and marks the row requested, but
        # absence is never proven (process-identity-missing), so the row stays
        # open with no settled note and no sidecar — fail-closed pending that a
        # later recover retries, never a sealed cancelled row.
        self._unit_route()
        leg = self._unit_leg(launch_claimed="1", launch_started="1")
        done = self._cli_close()
        self.assertEqual(done.returncode, 0, done.stderr)
        outcome = json.loads(done.stdout)
        self.assertEqual(outcome["state"], "termination-pending", outcome)
        fields, meta = CLOSE._rows(self.jobs)[leg["attempt_id"]]
        self.assertEqual(fields[1], "open")
        self.assertEqual(meta["parent_close_requested"], "1")
        self.assertNotIn("parent_close_settled", meta)
        self.assertNotIn("note", meta)
        intent = CLOSE.intent(self.route, self.jobs)
        self.assertIsNotNone(intent)
        self.assertFalse(intent["stop_resources"])
        self.assertFalse(self.path.with_suffix(".outcome.json").exists())


if __name__ == "__main__":
    unittest.main()
