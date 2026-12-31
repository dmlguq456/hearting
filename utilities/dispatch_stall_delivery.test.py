#!/usr/bin/env python3
"""Closed-loop fixtures for advisory attempt stalls and exact parent receipts."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import copy
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
SPEC = importlib.util.spec_from_file_location("peer_steward_stall_fixture",
                                              ROOT / "utilities/peer-steward.py")
peer_steward = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(peer_steward)
import peer_session_fixture  # noqa: E402  (the mocked `agent list` is the live-session table)
peer_session_fixture.install(peer_steward)

import dispatch_contract
from fixtures.host_scan import Descendants, scan_only  # noqa: E402
import dispatch_pending_delivery as pending
import dispatch_supervision as supervision
import peer_obligations
from harness_capabilities import parent_completion
from fleet.collectors.dispatch import _attempt_stall_attention
from fleet.collectors import dispatch as fleet_dispatch
from fleet import render as fleet_render
from fleet import route as fleet_route
from fleet.model import DispatchJob


class StallDeliveryLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stall-delivery-")
        self.addCleanup(self.tmp.cleanup)
        scan_only(self, Descendants())
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.attempt = "att-stall-loop"
        self.parent = "idle-parent-fixture"

    def _row(self, harness):
        carrier = parent_completion(harness)["carrier"]
        metadata = {
            "attempt_schema_version": "2", "dispatch_depth": "2",
            "transport": "headless", "execution_surface": "registered-headless",
            "registered_worker": "1", "fallback_hop": "same-harness-headless",
            "worker_type": "stage", "harness": harness,
            "route_id": "rt-stall", "route_hash": "sha256:" + "a" * 64,
            "route_node": "execute", "attempt_id": self.attempt,
            "parent_sid": self.parent, "parent_harness": harness,
            "parent_completion_delivery": carrier, "managed_sealed_batch_id": "",
            "pid_ns": dispatch_contract.process_namespace_identity() or "",
            "pid_observer_ns": dispatch_contract.process_namespace_identity() or "",
            "pid_scope": "host-visible",
        }
        self.jobs.write_text("2026-10-26T00:00:00Z\topen\t/repo\t" + str(self.root)
            + "\texecute\t" + ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n",
            encoding="utf-8")
        return metadata, carrier

    def _materialize_stall(self, harness):
        metadata, carrier = self._row(harness)
        with mock.patch.dict(os.environ, {
                "XDG_STATE_HOME": str(self.root / "xdg-state"),
                "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            observation = supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=100.0, row=("open", metadata),
                worktree=str(self.root))
        self.assertEqual(observation["state"], "stalled")
        before_registry = self.jobs.read_bytes()
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg-state"),
                                          "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation",
                return_value=dispatch_contract.AttemptExecutionObservation(
                    "absent", "carrier-only")), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch("peer_obligations.ensure_normal_runner"):
            records = supervision.materialize(self.jobs, {self.attempt}, reason="attempt-stalled")
        self.assertEqual(self.jobs.read_bytes(), before_registry)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["recipient_kind"], carrier)
        self.assertEqual(record["recipient_digest"], pending.recipient_digest(self.parent))
        self.assertEqual(record["state"], "pending")
        self.assertEqual(record["receipt"]["monitored_attempt_ids"], [self.attempt])
        with mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            self.assertTrue(supervision.notice_is_current(record))
        duty_id = peer_obligations.stable_duty_id("registered-batch", {
            "jobs": str(self.jobs.resolve()), "attempt_id": self.attempt,
            "session_id": self.parent, "harness": harness, "server": "default",
        }, record["delivery_id"])
        duty = peer_obligations.ObligationStore(self.jobs.parent).get(duty_id)
        self.assertEqual(duty["intent"]["notice_delivery_id"], record["delivery_id"])
        self.assertEqual(duty["intent"]["notice_digest"], record["receipt_digest"])
        return metadata, carrier, record, duty

    def _materialize_nested_stall(self, harness):
        self.owner_attempt = "att-stall-owner-" + harness
        self.attempt = "att-stall-child-" + harness
        self.parent = "idle-parent-" + harness
        self.immediate_parent = "owner-session-" + harness
        carrier = parent_completion(harness)["carrier"]
        common = {
            "attempt_schema_version": "2", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "harness": harness,
            "route_id": "rt-nested-stall", "route_hash": "sha256:" + "b" * 64,
            "parent_harness": harness,
            "pid_ns": dispatch_contract.process_namespace_identity() or "",
            "pid_observer_ns": dispatch_contract.process_namespace_identity() or "",
            "pid_scope": "host-visible",
        }
        owner = {**common, "dispatch_depth": "1", "worker_type": "owner",
            "unit": "_kernel/owner", "route_node": "_owner",
            "attempt_id": self.owner_attempt, "parent_sid": self.parent,
            "parent_completion_delivery": carrier, "managed_sealed_batch_id": ""}
        child = {**common, "dispatch_depth": "2", "worker_type": "stage",
            "unit": "dev/backend", "route_node": "execute",
            "attempt_id": self.attempt, "parent_attempt_id": self.owner_attempt,
            "parent_sid": self.immediate_parent,
            "parent_completion_delivery": carrier, "managed_sealed_batch_id": ""}
        lines = []
        for slug, metadata in (("owner", owner), ("child", child)):
            lines.append("2026-10-26T00:00:00Z\topen\t/repo\t" + str(self.root)
                + "\t" + slug + "\t" + ",".join(f"{key}={value}"
                    for key, value in metadata.items()))
        self.jobs.write_text("\n".join(lines) + "\n", encoding="utf-8")
        before_registry = self.jobs.read_bytes()
        with mock.patch.dict(os.environ, {
                "XDG_STATE_HOME": str(self.root / "xdg-state"),
                "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            observation = supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=100.0, row=("open", child),
                worktree=str(self.root))
        self.assertEqual(observation["state"], "stalled")
        with mock.patch.dict(os.environ, {
                "XDG_STATE_HOME": str(self.root / "xdg-state"),
                "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation",
                return_value=dispatch_contract.AttemptExecutionObservation(
                    "absent", "carrier-only")), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch("peer_obligations.ensure_normal_runner"):
            records = supervision.materialize(
                self.jobs, {self.attempt}, reason="attempt-stalled")
        self.assertEqual(self.jobs.read_bytes(), before_registry)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["recipient_kind"], carrier)
        self.assertEqual(record["recipient_digest"], pending.recipient_digest(self.parent))
        self.assertEqual(record["receipt"]["owner_attempt_id"], self.owner_attempt)
        self.assertEqual(record["receipt"]["monitored_attempt_ids"], [self.attempt])
        self.assertEqual(record["receipt"]["recipient_thread_id"], self.parent)
        with mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            self.assertTrue(supervision.notice_is_current(record))
        duty_id = peer_obligations.stable_duty_id("registered-batch", {
            "jobs": str(self.jobs.resolve()), "attempt_id": self.owner_attempt,
            "session_id": self.parent, "harness": harness, "server": "default",
        }, record["delivery_id"])
        duty = peer_obligations.ObligationStore(self.jobs.parent).get(duty_id)
        self.assertEqual(duty["intent"]["notice_delivery_id"], record["delivery_id"])
        return child, record

    def _collect_fleet_jobs(self):
        with mock.patch.object(fleet_dispatch, "_scan_processes", return_value=[]), \
             mock.patch.object(fleet_dispatch, "_live_attempt_ids", return_value=set()), \
             mock.patch.object(fleet_dispatch, "_dispatch_liveness", return_value="working"), \
             mock.patch.object(fleet_dispatch, "_note_home_view", return_value=True), \
             mock.patch.object(fleet_dispatch, "_build_codex_rollout_index", return_value=None), \
             mock.patch.object(fleet_dispatch, "_reconcile_drill_rows", side_effect=lambda jobs, *a, **k: jobs), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch.object(fleet_dispatch, "_enrich_claude_stream_session"), \
             mock.patch.object(fleet_dispatch, "_enrich_codex_attempt_session"), \
             mock.patch.object(fleet_dispatch, "_enrich_opencode_attempt_session"), \
             mock.patch.object(fleet_dispatch, "_enrich_attempt_summary"):
            return fleet_dispatch.collect(jobs_path=str(self.jobs), fast_first=True)

    def test_nested_child_notice_projects_through_fleet_and_clears_after_recovery(self):
        child_metadata, record = self._materialize_nested_stall("codex")
        jobs = self._collect_fleet_jobs()
        child_job = next(job for job in jobs if job.attempt_id == self.attempt)
        self.assertEqual(child_job.parent_sid, self.immediate_parent)
        self.assertEqual(child_job.stall_observation["delivery_id"], record["delivery_id"])
        node = fleet_route._node_state("execute", [child_job], {}, now=200.0)
        self.assertEqual(node["state"], "attention")
        text, _color, _mark = fleet_render._route_node_text({"id": "execute", **node})
        self.assertIn("! stalled", text)

        with mock.patch.object(dispatch_contract, "attempt_execution_observation",
                return_value=dispatch_contract.AttemptExecutionObservation(
                    "active", "runtime-command-live")), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            recovered = supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=200.0, row=("open", child_metadata),
                worktree=str(self.root))
        self.assertEqual(recovered["state"], "active")
        recovered_jobs = self._collect_fleet_jobs()
        recovered_child = next(job for job in recovered_jobs if job.attempt_id == self.attempt)
        self.assertIsNone(recovered_child.stall_observation)
        recovered_node = fleet_route._node_state(
            "execute", [recovered_child], {}, now=300.0)
        self.assertEqual(recovered_node["state"], "active")
        recovered_text, _color, _mark = fleet_render._route_node_text(
            {"id": "execute", **recovered_node})
        self.assertNotIn("! stalled", recovered_text)

    def test_nested_fleet_binding_rejects_wrong_member_digest_and_recipient(self):
        _child, record = self._materialize_nested_stall("codex")
        state_path = self.root / "watchdog" / f"{self.attempt}.json"
        original_bytes = state_path.read_bytes()
        original_state = json.loads(original_bytes)
        original_stall = original_state["stall_observation"]
        import dispatch_supervision

        def collect_with(stall, retained_record, *, current=True, reader=None):
            state = dict(original_state)
            state["stall_observation"] = stall
            state_path.write_text(json.dumps(state), encoding="utf-8")
            read = reader or (lambda *_args, **_kwargs: retained_record)
            with mock.patch("dispatch_pending_delivery.read", side_effect=read), \
                 mock.patch.object(dispatch_supervision, "notice_is_current",
                                   return_value=current):
                jobs = self._collect_fleet_jobs()
            return next(job for job in jobs if job.attempt_id == self.attempt)

        try:
            wrong_member = copy.deepcopy(record)
            wrong_member["receipt"]["monitored_attempt_ids"] = ["att-other-member"]
            wrong_member["receipt_digest"] = supervision.receipt_digest(wrong_member["receipt"])
            stall = dict(original_stall, notice_digest=wrong_member["receipt_digest"])
            self.assertIsNone(collect_with(stall, wrong_member).stall_observation)

            wrong_digest = copy.deepcopy(record)
            wrong_digest["receipt_digest"] = "sha256:" + "0" * 64
            self.assertIsNone(collect_with(original_stall, wrong_digest).stall_observation)

            wrong_recipient_stall = dict(original_stall,
                delivery_recipient_thread_id=self.immediate_parent,
                delivery_recipient_digest=pending.recipient_digest(self.immediate_parent))
            requested = []
            def exact_key_read(root, recipient, delivery_id):
                requested.append(recipient)
                return record
            self.assertIsNone(collect_with(
                wrong_recipient_stall, record, reader=exact_key_read).stall_observation)
            self.assertEqual(requested, [self.immediate_parent])
        finally:
            state_path.write_bytes(original_bytes)

    def test_observation_retention_courier_exact_receive_and_recovery_for_each_adapter(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness), tempfile.TemporaryDirectory(
                    prefix=f"stall-{harness}-") as root:
                self.root = Path(root)
                self.jobs = self.root / "jobs.log"
                self.attempt = "att-stall-loop-" + harness
                self.parent = "idle-parent-" + harness
                metadata, carrier, record, duty = self._materialize_stall(harness)
                store = peer_obligations.ObligationStore(self.jobs.parent)
                stall_state_path = self.root / "watchdog" / f"{self.attempt}.json"
                initial_episode = json.loads(stall_state_path.read_text(encoding="utf-8"))[
                    "stall_observation"]["episode_id"]
                expected = (harness, self.parent)
                fleet_job = DispatchJob(key="code", route_id=metadata["route_id"],
                    route_hash=metadata["route_hash"], route_node=metadata["route_node"],
                    attempt_id=self.attempt, parent_sid=self.parent,
                    worker_type="stage", status="open", liveness="working")
                fleet_job._registry_path = str(self.jobs)
                fleet_job._launch_home = str(self.root)
                census = {"result": {"agents": [{"agent": harness, "pane_id": "w1:p5",
                    "agent_session": {"value": self.parent}}]}}
                peer_root = self.root / "peer-state"

                def receive(args, *, expected_recipient, on_prepared, producer_binding):
                    self.assertEqual(expected_recipient, expected)
                    body = Path(args.body_file).read_text(encoding="utf-8")
                    sender = {"harness": "runtime", "session_id": None,
                              "name": "Hearting runtime"}
                    recipient = {"harness": harness, "session_id": self.parent}
                    text, ref = peer_steward.peer_message.prepare_peer_message(
                        body, sender, recipient, defer=True, refs=list(args.ref),
                        producer_binding=producer_binding)
                    on_prepared(ref)
                    self.assertEqual(peer_steward.peer_message.receive_peer_message(
                        text, recipient), 0)
                    return 0

                with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(peer_root),
                                                  "XDG_STATE_HOME": str(self.root / "xdg-state")}), \
                     mock.patch.object(dispatch_contract, "attempt_execution_observation",
                        return_value=dispatch_contract.AttemptExecutionObservation(
                            "absent", "carrier-only")), \
                     mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
                     mock.patch.object(peer_steward.subprocess, "run",
                        return_value=SimpleNamespace(stdout=json.dumps(census), returncode=0)), \
                     mock.patch.object(peer_steward, "_resolve_target", return_value=expected), \
                     mock.patch.object(peer_steward, "cmd_prompt", side_effect=receive), \
                     mock.patch.object(peer_steward, "_settle_claude_native_dispatch_receipt",
                        return_value=False):
                    self.assertTrue(supervision.notice_is_current(record))
                    state_path = self.root / "watchdog" / f"{self.attempt}.json"
                    before_fleet = state_path.read_bytes()
                    self.assertEqual(_attempt_stall_attention(fleet_job)["delivery_id"],
                                     record["delivery_id"])
                    self.assertEqual(state_path.read_bytes(), before_fleet)
                    peer_steward._resume_registered_obligation(duty, store)
                    transferred = (store.get(duty["id"]).get("observation") or {}).get("transfer_ref")
                    self.assertTrue(transferred)
                    exact = pending.read(self.jobs.parent, self.parent, record["delivery_id"])
                    self.assertEqual(exact["state"], "acked")
                    self.assertEqual(exact["receipt_digest"], record["receipt_digest"])
                    self.assertEqual((exact.get("receipt") or {}).get("reason"), "attempt-stalled")
                    body = supervision.render_text(record["receipt"])
                    self.assertIn("no exact runtime/command process", body)
                    self.assertIn("dispatch-registry.py reconcile --jobs", body)
                    peer_steward._resume_registered_obligation(store.get(duty["id"]), store)
                    self.assertEqual(store.get(duty["id"])["state"], "complete")

                    # ACK proves the receiver consumed this advisory, not that the
                    # attempt recovered. A fresh observation of progress clears it.
                    self.assertTrue(supervision.notice_is_current(record))
                    with mock.patch.object(dispatch_contract, "attempt_execution_observation",
                            return_value=dispatch_contract.AttemptExecutionObservation(
                                "active", "runtime-command-live")), \
                         mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
                        current = supervision.update_attempt_stall_observation(
                            self.jobs, self.attempt, now=200.0, row=("open", metadata),
                            worktree=str(self.root))
                        self.assertEqual(current["state"], "active")
                        self.assertFalse(supervision.notice_is_current(record))
                        self.assertIsNone(_attempt_stall_attention(fleet_job))
                    with mock.patch.object(dispatch_contract, "attempt_execution_observation",
                            return_value=dispatch_contract.AttemptExecutionObservation(
                                "absent", "carrier-only")), \
                         mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
                         mock.patch("peer_obligations.ensure_normal_runner"):
                        new_episode = supervision.update_attempt_stall_observation(
                            self.jobs, self.attempt, now=300.0, row=("open", metadata),
                            worktree=str(self.root))
                        next_notice = supervision.materialize(
                            self.jobs, {self.attempt}, reason="attempt-stalled")[0]
                    self.assertEqual(new_episode["state"], "stalled")
                    self.assertNotEqual(new_episode["episode_id"], initial_episode)
                    self.assertNotEqual(next_notice["delivery_id"], record["delivery_id"])
                    self.assertEqual(self.jobs.read_text(encoding="utf-8").split("\t")[1], "open")

    def test_a_notice_observes_its_attempt_once_per_collection_pass(self):
        """notice_is_current asks about the stall twice (revision, then pending). Inside a Fleet pass the
        first observation is the pass's; outside one, and in the next pass, each question observes."""
        from fleet import pass_scope
        _metadata, _carrier, record, _duty = self._materialize_stall("claude")
        env = {"XDG_STATE_HOME": str(self.root / "xdg-state"),
               "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}
        real = supervision.update_attempt_stall_observation
        with mock.patch.dict(os.environ, env), mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            with mock.patch.object(supervision, "update_attempt_stall_observation", wraps=real) as observe:
                supervision.notice_is_current(record)
                outside = observe.call_count
            with mock.patch.object(supervision, "update_attempt_stall_observation", wraps=real) as observe:
                with pass_scope.collection_pass():
                    supervision.notice_is_current(record)
                    first_pass = observe.call_count
                with pass_scope.collection_pass():
                    supervision.notice_is_current(record)
                    both_passes = observe.call_count
        self.assertEqual(outside, 2)                 # no pass: every question observes
        self.assertEqual(first_pass, 1)              # in a pass one observation serves both questions
        self.assertEqual(both_passes, 2)             # the next pass observes again

    def test_a_carried_row_across_two_passes_sees_the_stall_threshold_the_clock_crossed(self):
        """A warm process carries one row object from pass to pass. What the first pass observed
        (a clock before the stall threshold) is not what the second pass sees once the clock has
        crossed it: the second pass observes again, from its own clock, exactly as a fresh call does."""
        from fleet import pass_scope
        _metadata, _carrier, record, _duty = self._materialize_stall("claude")
        env = {"XDG_STATE_HOME": str(self.root / "xdg-state"),
               "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}
        receipt = record["receipt"]
        window = 300.0                      # update_attempt_stall_observation's progress window
        before_threshold, past_threshold = 100.0 + 10.0, 100.0 + 2 * window + 100.0
        with mock.patch.dict(os.environ, env), mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            rows = supervision._rows(Path(receipt["job_registry"]),
                                     set(receipt["monitored_attempt_ids"]) | {receipt["owner_attempt_id"]})
            carried = rows[self.attempt]    # the one row object both passes are handed
            seen = []
            real = supervision.update_attempt_stall_observation

            def observe(*args, **kwargs):
                seen.append(real(*args, **kwargs))
                return seen[-1]

            with mock.patch.object(supervision, "_rows", return_value=rows), \
                 mock.patch.object(supervision, "update_attempt_stall_observation", side_effect=observe):
                with mock.patch.object(supervision.time, "time", return_value=before_threshold):
                    with pass_scope.collection_pass():
                        first = supervision._stall_observation_for_notice(self.jobs, self.attempt, carried)
                        self.assertTrue(supervision.notice_is_current(record))
                with mock.patch.object(supervision.time, "time", return_value=past_threshold):
                    with pass_scope.collection_pass():
                        second = supervision._stall_observation_for_notice(self.jobs, self.attempt, carried)
                        still_current = supervision.notice_is_current(record)
            fresh = real(self.jobs, self.attempt, now=past_threshold, persist=False, row=carried)
        self.assertEqual(first["observed_at"], before_threshold)
        self.assertEqual(first["quiet_windows"], 0)
        self.assertEqual(fresh["quiet_windows"], 2)               # the threshold the clock crossed
        self.assertEqual(second, fresh)                           # computed again, from the second clock
        self.assertEqual(second["observed_at"], past_threshold)
        self.assertEqual(second["quiet_windows"], 2)
        self.assertTrue(still_current)
        self.assertEqual(seen[-1]["observed_at"], past_threshold)   # notice_is_current's own question too

    def test_normal_observer_reentry_discovers_sidecarless_open_attempt_once(self):
        metadata, carrier = self._row("codex")
        before = self.jobs.read_bytes()
        execution = dispatch_contract.AttemptExecutionObservation("absent", "carrier-only")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg-state"),
                                          "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation",
                return_value=execution), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch("peer_obligations.ensure_normal_runner"):
            first = supervision.update_open_attempt_stall_observations(self.jobs)
            second = supervision.update_open_attempt_stall_observations(self.jobs)
            signature = supervision.stall_observer_signature(self.jobs)
        self.assertEqual(len(first), 1)
        self.assertEqual([item["delivery_id"] for item in first],
                         [item["delivery_id"] for item in second])
        self.assertEqual(len(signature), 1)
        self.assertEqual(signature[0][0], self.attempt)
        self.assertEqual(self.jobs.read_bytes(), before)
        duties = peer_obligations.ObligationStore(self.jobs.parent).list(
            states={"pending"}, kinds={"registered-batch"})
        self.assertEqual(len(duties), 1)
        self.assertEqual(duties[0]["intent"]["carrier"], carrier)
        with mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            self.assertTrue(supervision.has_unowned_stall_observation(self.jobs))

    def test_a_seat_handed_over_after_the_send_check_is_read_again_before_a_stall_notice(self):
        # The runner's pass answers from one lineage observation; this last question may not.
        import dispatch_recipient_receipt as receipts
        import dispatch_seat_handover as handover
        import session_tidy
        from peer_read_context import PeerReadContext

        with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state"),
                                          "XDG_STATE_HOME": str(self.root / "xdg-state")}), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation",
                return_value=dispatch_contract.AttemptExecutionObservation("absent", "carrier-only")):
            metadata, _carrier, record, duty = self._materialize_stall("codex")
            store = peer_obligations.ObligationStore(self.jobs.parent)
            owner = {**metadata, "dispatch_depth": "1", "worker_type": "owner"}
            self.jobs.write_text(self.jobs.read_text(encoding="utf-8").replace(
                "dispatch_depth=2", "dispatch_depth=1").replace("worker_type=stage", "worker_type=owner"),
                encoding="utf-8")
            send_current = receipts.claimed_send_current

            def checked_then_handed_over(*args, **kwargs):
                answer = send_current(*args, **kwargs)
                self.assertTrue(answer)
                session_tidy._append_ledger_entry(session_tidy.Seat("pane", "stall-seat"), {
                    "event": "handover", "source": "retire", "harness": "codex", "sid": "next-session",
                    "from": {"harness": "codex", "sid": self.parent}, "ts": 1,
                    "bindings": [handover.binding_of(self.jobs, owner)]})
                return answer

            context = PeerReadContext(registry_append_only=True)
            with context.pinned_lineage(), \
                 mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
                 mock.patch("peer_address.presence", return_value="present"), \
                 mock.patch.object(receipts, "claimed_send_current",
                                   side_effect=checked_then_handed_over) as checked, \
                 mock.patch.object(peer_steward, "cmd_prompt", return_value=1) as send:
                peer_steward._resume_registered_obligation(duty, store, read_context=context)
            checked.assert_called_once()
            send.assert_not_called()
            self.assertEqual(handover.effective_parent(owner, self.jobs), "next-session")
            self.assertEqual(pending.read(self.jobs.parent, self.parent, record["delivery_id"])["state"], "pending")

    def test_an_ended_stall_is_closed_when_the_carrier_that_held_it_is_gone(self):
        # 12-30: six such notices, the oldest two months old, kept the claim of a runner from
        # before a reboot; every pass judged them again and was refused the claim to close them.
        metadata, _carrier, record, duty = self._materialize_stall("claude")
        store = peer_obligations.ObligationStore(self.jobs.parent)
        path = pending.record_path(self.jobs.parent, self.parent, record["delivery_id"])
        running = dispatch_contract.AttemptExecutionObservation("active", "runtime-command-live")
        with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state"),
                                          "XDG_STATE_HOME": str(self.root / "xdg-state")}), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation", return_value=running), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False):
            supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=200.0, row=("open", metadata), worktree=str(self.root))
            pending.claim(self.jobs.parent, self.parent, record["delivery_id"], claim_owner="another-carrier",
                          lease_seconds=300)
            with self.assertRaises(pending.PendingDeliveryError):
                peer_steward._resume_registered_obligation(duty, store)
            held = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((held["state"], held["claim_owner"]), ("claimed", "another-carrier"))
            # The claim times of an earlier boot lie ahead of this one's clock.
            ahead = time.monotonic_ns() + 30 * 86400 * 10**9
            path.write_text(json.dumps({**held, "claimed_at_ns": ahead, "claim_deadline_ns": ahead + 1}),
                            encoding="utf-8")
            peer_steward._resume_registered_obligation(duty, store)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["state"], "rejected")
        self.assertEqual(store.get(duty["id"])["state"], "complete")

    def test_one_pass_walks_the_process_table_once_for_all_its_stall_notices(self):
        import dispatch_contract_process as processes
        from peer_read_context import PeerReadContext
        _metadata, _carrier, _record, duty = self._materialize_stall("claude")
        store = peer_obligations.ObligationStore(self.jobs.parent)
        census = {"result": {"agents": []}}
        with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state"),
                                          "XDG_STATE_HOME": str(self.root / "xdg-state")}), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch.object(peer_steward.subprocess, "run",
                return_value=SimpleNamespace(stdout=json.dumps(census), returncode=0)), \
             mock.patch.object(processes, "scan_process_table", wraps=processes.scan_process_table) as walk:
            context = PeerReadContext(registry_append_only=True)
            for _notice in range(3):
                peer_steward._resume_registered_obligation(store.get(duty["id"]), store, read_context=context)
            self.assertEqual(walk.call_count, 1)
            peer_steward._resume_registered_obligation(
                store.get(duty["id"]), store, read_context=PeerReadContext(registry_append_only=True))
            self.assertEqual(walk.call_count, 2, "the next pass looks again")
        self.assertEqual(store.get(duty["id"])["state"], "pending")

    def test_recovery_after_claim_is_rechecked_before_any_parent_send(self):
        import dispatch_pending_delivery as queue
        metadata, _carrier, record, duty = self._materialize_stall("codex")
        store = peer_obligations.ObligationStore(self.jobs.parent)
        current = {"execution": dispatch_contract.AttemptExecutionObservation(
            "absent", "carrier-only")}
        census = {"result": {"agents": [{"agent": "codex", "pane_id": "w1:p5",
            "agent_session": {"value": self.parent}}]}}
        original_claim = queue.claim_ready_batch
        sends = []

        def claim_then_recover(*args, **kwargs):
            claimed = original_claim(*args, **kwargs)
            current["execution"] = dispatch_contract.AttemptExecutionObservation(
                "active", "runtime-command-live")
            supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=200.0, row=("open", metadata),
                worktree=str(self.root))
            return claimed

        with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state"),
                                          "XDG_STATE_HOME": str(self.root / "xdg-state")}), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation",
                               side_effect=lambda _meta: current["execution"]), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch.object(peer_steward.subprocess, "run",
                return_value=SimpleNamespace(stdout=json.dumps(census), returncode=0)), \
             mock.patch.object(peer_steward, "_resolve_target", return_value=("codex", self.parent)), \
             mock.patch.object(queue, "claim_ready_batch", side_effect=claim_then_recover), \
             mock.patch.object(peer_steward, "cmd_prompt", side_effect=lambda *a, **k:
                sends.append((a, k)) or 0), \
             mock.patch.object(peer_steward.peer_message, "bind_dispatch_notice"), \
             mock.patch.object(peer_steward.peer_message, "prepare_peer_message",
                side_effect=AssertionError("stale notice must not prepare a transfer")):
            peer_steward._resume_registered_obligation(duty, store)
            peer_steward._resume_registered_obligation(store.get(duty["id"]), store)

        self.assertEqual(sends, [])
        latest = pending.read(self.jobs.parent, self.parent, record["delivery_id"])
        self.assertEqual(latest["state"], "rejected")
        self.assertEqual(store.get(duty["id"])["state"], "complete")


class StartGapNoticeTest(unittest.TestCase):
    """Backlog 11-17/11-29: routes started together got "no exact runtime/command process is
    present" before their first turn. The observer saw a registered owner row whose launcher
    had not recorded a process yet. Only a recorded launch makes an absent process a stall."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stall-start-gap-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.attempt = "att-start-gap-owner"
        self.parent = "start-gap-parent"
        self.env = {"XDG_STATE_HOME": str(self.root / "xdg-state"),
                    "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}

    def _owner_row(self, **launch):
        metadata = {
            "attempt_schema_version": "2", "dispatch_depth": "1",
            "transport": "headless", "execution_surface": "registered-headless",
            "registered_worker": "1", "fallback_hop": "same-harness-headless",
            "worker_type": "owner", "harness": "claude",
            "route_id": "rt-start-gap", "route_hash": "sha256:" + "c" * 64,
            "route_node": "one-shot", "attempt_id": self.attempt,
            "parent_sid": self.parent, "parent_harness": "claude",
            "parent_completion_delivery": parent_completion("claude")["carrier"],
            "managed_sealed_batch_id": "", **launch,
        }
        self.jobs.write_text("2026-11-29T16:11:00Z\topen\t/repo\t" + str(self.root)
            + "\tone-shot\t" + ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n",
            encoding="utf-8")
        return metadata

    def _observer_pass(self):
        census = dispatch_contract.AttemptExecutionObservation("absent", "attempt-tag-census-empty")
        with mock.patch.dict(os.environ, self.env), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation", return_value=census), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch("peer_obligations.ensure_normal_runner"):
            records = supervision.update_open_attempt_stall_observations(self.jobs)
            observation = supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, persist=False)
            signature = supervision.stall_observer_signature(self.jobs)
            bodies = [supervision.render_text(record["receipt"]) for record in records]
        return records, observation, signature, bodies

    def test_a_registered_owner_before_its_launch_gets_no_stall_notice(self):
        for launch in ({"launch_claimed": "0"}, {"launch_claimed": "1"}):
            with self.subTest(**launch):
                self._owner_row(**launch)
                records, observation, signature, _bodies = self._observer_pass()
                self.assertEqual(records, [])
                self.assertEqual(observation["state"], "observing")
                self.assertNotEqual(observation["reason"], "execution-absent")
                self.assertEqual(signature, ())
                self.assertEqual(peer_obligations.ObligationStore(self.jobs.parent).list(
                    states={"pending"}, kinds={"registered-batch"}), [])

    def test_a_launched_owner_whose_process_is_gone_still_gets_the_notice(self):
        self._owner_row(launch_claimed="1", launch_started="1", pid="4242", pid_start="777",
                        pid_ns=dispatch_contract.process_namespace_identity() or "pid:[1]")
        records, observation, _signature, bodies = self._observer_pass()
        self.assertEqual((observation["state"], observation["reason"]), ("stalled", "execution-absent"))
        self.assertEqual(len(records), 1)
        self.assertIn("no exact runtime/command process", bodies[0])

    def test_a_registered_owner_that_never_launches_is_still_noticed_after_the_windows(self):
        metadata = self._owner_row(launch_claimed="1")
        census = dispatch_contract.AttemptExecutionObservation("absent", "attempt-tag-census-empty")
        with mock.patch.dict(os.environ, self.env), \
             mock.patch.object(dispatch_contract, "attempt_execution_observation", return_value=census), \
             mock.patch.object(supervision, "_attempt_human_wait", return_value=False), \
             mock.patch("peer_obligations.ensure_normal_runner"):
            first = supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=100.0, row=("open", metadata))
            later = supervision.update_attempt_stall_observation(
                self.jobs, self.attempt, now=100.0 + 2 * 300.0 + 1, row=("open", metadata))
            with mock.patch.object(supervision.time, "time", return_value=100.0 + 2 * 300.0 + 2):
                records = supervision.materialize(self.jobs, {self.attempt}, reason="attempt-stalled")
                body = supervision.render_text(records[0]["receipt"]) if records else ""
        self.assertEqual(first["state"], "observing")
        self.assertEqual(later["state"], "unknown")
        self.assertEqual(len(records), 1)
        self.assertIn("execution or progress is unverified", body)


class UnverifiedEndNoticeTest(unittest.TestCase):
    """2026-12-23: four units wrote their report and stayed open, because a process nobody could read
    held the check that their own processes had ended. Each time another process took that place the
    parent was told again, as if something new had happened."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="unverified-end-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.attempt = "att-unverified-end"
        self.reason, self.seen = "procfs-environ:4242:same-uid-unobservable", ()
        metadata = {
            "attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "worker_type": "review", "harness": "claude",
            "capability": "unit", "route_id": "rt-unverified-end", "route_hash": "sha256:" + "e" * 64,
            "route_node": "unit", "attempt_id": self.attempt, "parent_sid": "unverified-end-parent",
            "parent_harness": "claude", "parent_completion_delivery": parent_completion("claude")["carrier"],
            "managed_sealed_batch_id": "", "launch_claimed": "1", "launch_started": "1",
        }
        self.log = self.root / "worker.jsonl"
        self.artifact_root = self.root / ".agent_reports"
        self.report = self.artifact_root / "campaigns" / "c" / "artifacts" / "report.md"
        self.report.parent.mkdir(parents=True)
        self.report.write_text("# Report\n\nFinal verdict: approved\n", encoding="utf-8")
        os.utime(self.report, (1_797_880_758, 1_797_880_758))
        metadata.update(log_file=str(self.log), artifact_root=str(self.artifact_root))
        self.jobs.write_text(f"2026-12-22T09:00:00Z\topen\t/repo\t{self.root}\tunit\t"
                             + ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n",
                             encoding="utf-8")
        for patcher in (
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg-state"),
                                             "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}),
                mock.patch.object(dispatch_contract, "attempt_execution_observation", side_effect=lambda _meta: (
                    dispatch_contract.AttemptExecutionObservation("unknown", self.reason, self.seen))),
                mock.patch.object(supervision, "_attempt_human_wait", return_value=False),
                mock.patch("peer_obligations.ensure_normal_runner")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def observe(self, now):
        """The runner's own pass at `now`: the deliveries it records and the notice each one shows."""
        with mock.patch.object(supervision.time, "time", return_value=now):
            records = supervision.update_open_attempt_stall_observations(self.jobs)
            self.texts = [supervision.render_text(record["receipt"]) for record in records]
        return [record["delivery_id"] for record in records]

    def test_the_same_wait_on_another_process_is_not_told_again(self):
        start = 1_797_900_000.0
        self.assertEqual(self.observe(start), [])
        self.reason = "procfs-environ:4300:same-uid-unobservable"      # inside the first ten minutes
        self.assertEqual(self.observe(start + 300), [])
        first = self.observe(start + 601)
        self.assertEqual(len(first), 1)
        for after, pid in ((700, 5001), (1400, 5002), (4000, 5003)):
            self.reason = f"procfs-environ:{pid}:same-uid-unobservable"
            self.assertEqual(self.observe(start + after), first, pid)
        self.assertEqual(len(list((self.root / "pending-delivery").glob("*/delivery-*.json"))), 1)
        # Another kind of doubt is another wait, with its own ten minutes.
        self.reason = "observer-namespace-mismatch"
        self.assertEqual(self.observe(start + 4100), [])

    def notice(self, *events):
        """The one notice of an unverified attempt whose log holds `events`."""
        self.log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        start = 1_797_900_000.0
        self.observe(start)
        self.observe(start + 601)
        self.assertEqual(len(self.texts), 1)
        print(self.texts[0], flush=True)
        return self.texts[0]

    def result(self, *lines):
        return {"type": "result", "subtype": "success", "is_error": False, "result": "\n".join(lines)}

    def test_a_result_already_in_the_log_is_named_instead_of_an_unverified_end(self):
        text = self.notice(self.result(f"artifact: {self.report}", "verdict: PASS", "blocker: none"))
        written = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.report.stat().st_mtime))
        self.assertIn(
            f"rt-unverified-end/unit attempt {self.attempt}: the worker already handed over its result "
            "(verdict PASS); only the check that its processes ended remains. Read that result instead "
            f"of starting the work again: {self.report} (last written {written}). This notice did not start", text)
        self.assertNotIn("do not infer that it ended", text)
        self.assertIn(f"--attempt {self.attempt}.", text)

    def test_a_result_that_is_no_pass_is_to_be_read_and_nothing_more(self):
        written = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.report.stat().st_mtime))
        head = f"rt-unverified-end/unit attempt {self.attempt}: the worker already handed over its result "
        blocked = f". Blocker reported: which port to use? (the last lines of {self.log})"
        for verdict, blocker, artifact, rest in (
                ("FAIL", "the check failed", self.report, f". Read that result: {self.report} (last written {written})"),
                ("BLOCKED", "which port to use?", self.report,
                 f". Read that result: {self.report} (last written {written}){blocked}"),
                ("BLOCKED", "which port to use?", "-", blocked),
                ("BLOCKED", "none", self.report, f". Read that result: {self.report} (last written {written})")):
            with self.subTest(verdict=verdict, blocker=blocker, artifact=artifact):
                text = self.notice(self.result(f"artifact: {artifact}", f"verdict: {verdict}", f"blocker: {blocker}"))
                self.assertIn(f"{head}(verdict {verdict}); only the check that its processes ended remains"
                              f"{rest}. This notice did not start", text)
                (self.root / "watchdog" / f"{self.attempt}.json").unlink()

    def test_a_process_it_left_running_keeps_the_end_unverified(self):
        events = self.result(f"artifact: {self.report}", "verdict: PASS", "blocker: none")
        left = (4242, "777", "unclassified:python3")
        for reason, seen in (("attempt-process-role-unclassified", (left,)),
                             ("attempt-command-unreadable:13", ()),
                             ("procfs-environ:4300:same-uid-unobservable", (left,))):
            with self.subTest(reason=reason, seen=seen):
                self.reason, self.seen = reason, seen
                text = self.notice(events)
                self.assertIn("execution or progress is unverified; do not infer that it ended", text)
                self.assertNotIn("handed over its result", text)
                (self.root / "watchdog" / f"{self.attempt}.json").unlink()

    def test_without_a_valid_result_the_end_stays_unverified(self):
        turn = {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "working"}]}}
        parked = self.result("runtime_wait: registered-children")
        missing = self.result(f"artifact: {self.report}.gone", "verdict: PASS", "blocker: none")
        for name, events in (("no result", (turn,)), ("a parked turn", (parked,)), ("its artifact is absent", (missing,))):
            with self.subTest(name):
                text = self.notice(*events)
                self.assertIn(f"rt-unverified-end/unit attempt {self.attempt}: execution or progress is "
                              "unverified; do not infer that it ended. This notice", text)
                (self.root / "watchdog" / f"{self.attempt}.json").unlink()


class StageHandoffNoticeTest(unittest.TestCase):
    """2026-12-21 13:39 and 16:28 (rt-f5011149567ccf52): an implementation review ended with PASS,
    the observer read its still-open row 6 s later, and the parent was told that "route settlement
    or its completion marker remains pending". The owner was parked on that review and closed it
    another 5-6 s later. The step between two stages is not a stall while its live taker has it.

    Real registry rows, real processes, the real observer pass and pending-delivery records; only
    the /proc census of the ended worker is fixed to "absent"."""

    ENDED = {
        "claude": [{"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "done"}]}},
                   {"type": "result", "subtype": "success", "result": "verdict: PASS"}],
        "codex": [{"type": "item.completed", "item": {"type": "agent_message", "id": "i1"}},
                  {"type": "turn.completed"}],
        "opencode": [{"type": "step_finish", "part": {"reason": "stop"}}],
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stage-handoff-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.log = self.root / "worker.jsonl"
        self.owner, self.worker = "att-handoff-owner", "att-handoff-review"
        self.t0 = 1_797_827_993.0
        for patcher in (
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "xdg-state"),
                                             "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-state")}),
                mock.patch.object(dispatch_contract, "attempt_execution_observation", side_effect=self._census),
                mock.patch.object(supervision, "_attempt_human_wait", return_value=False),
                mock.patch("peer_obligations.ensure_normal_runner")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _census(self, metadata):
        if metadata["attempt_id"] == self.worker:
            return dispatch_contract.AttemptExecutionObservation("absent", "attempt-tag-census-empty")
        # A parked owner is its supervisor process, which the census cannot classify.
        return dispatch_contract.AttemptExecutionObservation("unknown", "attempt-process-role-unclassified")

    def process(self):
        """A real process standing for the taker, as (process, its recorded identity)."""
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                start_new_session=True)
        self.addCleanup(self.end, proc)
        return proc, {"pid": str(proc.pid), "pgid": str(proc.pid),
                      "pid_start": dispatch_contract.process_start_ticks(proc.pid) or ""}

    @staticmethod
    def end(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    def rows(self, harness="claude", *, owner=None, owner_status="open", worker_status="open", **worker):
        """The registry as one owner with its ended stage worker, or one ended unit leg."""
        self.log.write_text("".join(json.dumps(line) + "\n" for line in self.ENDED[harness]), encoding="utf-8")
        namespace = dispatch_contract.process_namespace_identity() or ""
        common = {"attempt_schema_version": "2", "transport": "headless",
                  "execution_surface": "registered-headless", "registered_worker": "1",
                  "fallback_hop": "same-harness-headless", "route_hash": "sha256:" + "d" * 64,
                  "parent_sid": "handoff-parent", "parent_harness": "claude",
                  "parent_completion_delivery": parent_completion("claude")["carrier"],
                  "managed_sealed_batch_id": "", "pid_scope": "host-visible", "pid_ns": namespace,
                  "pid_observer_ns": namespace, "launch_lifecycle": "detached", "launch_started": "1"}
        rows = []
        if owner is not None:
            rows.append((owner_status, {**common, "attempt_id": self.owner, "dispatch_depth": "1",
                "worker_type": "owner", "harness": "claude", "owner_route_id": "rt-handoff", **owner}))
            worker["parent_attempt_id"] = self.owner
        rows.append((worker_status, {**common, "attempt_id": self.worker, "worker_type": "review",
            "dispatch_depth": "2" if owner is not None else "1", "harness": harness,
            "route_id": "rt-handoff", "route_node": "impl-review", "log_file": str(self.log),
            "pid": "99999998", "pid_start": "1", **worker}))
        temporary = self.jobs.with_name(".jobs.tmp")
        temporary.write_text("".join(
            f"2026-12-21T03:57:11Z\t{status}\t/repo\t{self.root}\t{meta['worker_type']}\t"
            + ",".join(f"{key}={value}" for key, value in meta.items()) + "\n" for status, meta in rows),
            encoding="utf-8")
        os.replace(temporary, self.jobs)

    def observe(self, after):
        """The runner's own pass `after` seconds from the worker's end: the notices it records."""
        with mock.patch.object(supervision.time, "time", return_value=self.t0 + after):
            records = supervision.update_open_attempt_stall_observations(self.jobs)
            self.signature = supervision.stall_observer_signature(self.jobs)
            self.texts = [supervision.render_text(record["receipt"]) for record in records]
            self.current = [supervision.notice_is_current(record) for record in records]
            self.running = supervision.running_route_ids(self.jobs, {"rt-handoff"})
        return sorted({record["delivery_id"] for record in records})

    def recorded(self):
        return sorted(path.stem for path in (self.root / "pending-delivery").glob("*/delivery-*.json"))

    def test_a_stage_ended_under_its_live_owner_writes_the_parent_nothing(self):
        for harness in self.ENDED:
            with self.subTest(harness=harness):
                _proc, identity = self.process()
                self.rows(harness, owner=identity)
                for after in (6.1, 30.0, 70.0, 599.0):   # recorded hand-overs: median 5 s, 527 of 529 inside the window
                    self.assertEqual(self.observe(after), [], after)
                    self.assertEqual(self.signature, ())   # nothing keeps the runner awake for it either
                    self.assertEqual(self.running, {"rt-handoff"})
                observation = supervision.update_attempt_stall_observation(
                    self.jobs, self.worker, persist=False, now=self.t0 + 70)
                self.assertEqual((observation["state"], observation["reason"]),
                                 ("observing", "settlement-unresolved"))
                self.rows(harness, owner=identity, worker_status="done", note="completed-marker",
                          failure_class="pass")
                self.assertEqual(self.observe(605.0), [])
                self.assertEqual(self.recorded(), [])
                (self.root / "watchdog" / f"{self.worker}.json").unlink()

    def test_a_live_owner_that_never_takes_the_result_is_noticed_once_after_the_window(self):
        _proc, identity = self.process()
        self.rows(owner=identity)
        self.assertEqual(self.observe(6.0), [])
        self.assertEqual(self.observe(605.0), [])
        first = self.observe(607.0)
        self.assertEqual(len(first), 1)   # one wait, one notice: the parked owner adds none of its own
        self.assertEqual((self.current, self.running), ([True], set()))
        self.assertIn("route settlement or its completion marker remains pending", self.texts[0])
        self.assertEqual(self.observe(900.0), first)
        self.assertEqual(self.observe(5000.0), first)
        self.assertEqual(self.recorded(), first)

    def test_a_dead_owner_is_noticed_once_at_the_next_pass(self):
        proc, identity = self.process()
        self.rows(owner=identity)
        self.assertEqual(self.observe(6.0), [])
        self.end(proc)
        first = self.observe(12.0)
        self.assertEqual(len(first), 1)
        self.assertIn("route settlement or its completion marker remains pending", self.texts[0])
        self.assertEqual(self.observe(700.0), first)
        self.assertEqual(self.recorded(), first)

    def test_a_closed_owner_or_a_reused_pid_takes_nothing(self):
        _proc, identity = self.process()
        for case, owner, status in (("closed", identity, "done"),
                                    ("pid-reused", {**identity, "pid_start": "1"}, "open")):
            with self.subTest(case=case):
                self.rows(owner=owner, owner_status=status)
                self.assertEqual(len(self.observe(6.0)), 1)
                (self.root / "watchdog" / f"{self.worker}.json").unlink()

    def test_a_unit_leg_is_with_its_own_watcher_and_noticed_when_that_is_gone(self):
        watcher, identity = self.process()
        self.rows(reap_watch="post-exit", reap_watch_pid=identity["pid"])
        self.assertEqual(self.observe(6.0), [])
        self.assertEqual(self.observe(30.0), [])
        self.end(watcher)
        first = self.observe(36.0)
        self.assertEqual(len(first), 1)
        self.assertEqual(self.observe(40.0), first)
        self.assertEqual(self.recorded(), first)

    def test_a_worker_gone_without_a_result_is_noticed_at_once_under_a_live_owner(self):
        _proc, identity = self.process()
        self.rows(owner=identity)
        self.log.write_text(json.dumps(self.ENDED["claude"][0]) + "\n", encoding="utf-8")
        self.assertEqual(len(self.observe(6.0)), 1)
        self.assertIn("no exact runtime/command process", self.texts[0])


if __name__ == "__main__":
    unittest.main()
