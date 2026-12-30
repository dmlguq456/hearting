#!/usr/bin/env python3
"""Retire readiness and refusal output from isolated registry and delivery evidence."""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import argparse
import base64
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import capacity_auto_resume as capacity
import dispatch_contract as dispatch
import dispatch_completion_join as completion
import dispatch_contract_process as processes
import dispatch_pending_delivery as delivery
import dispatch_registry_cache as registry_cache
import dispatch_replacement as replacement
import dispatch_seat_handover as handover
import dispatch_supervision as supervision
import dispatch_terminal_commit as terminal
import owner_route_binding
import peer_obligations as obligations
import route_parent_close as parent_close
import session_tidy
from route_identity import route_hash, route_id_from_hash
from workflow_state import WorkflowLedger


spec = importlib.util.spec_from_file_location("retire_bound_work_fixture",
    Path(__file__).with_name("peer-steward.py"))
steward = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = steward
spec.loader.exec_module(steward)


REAL_QUIESCENCE = processes._attempt_process_quiescence_impl       # before any test stands in for it


class RetireBoundWorkTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}))
        self.jobs = self.root / "jobs.log"
        self.identity = dict(harness="codex", session_id="sid-fixture", name="fixture",
                             pane="w1:pFixture", native_pid=424242, native_start="2")
        self.route = {"artifact_root": str(self.root), "nodes": [{"id": "execute", "terminal": True}]}
        self.route["route_hash"] = route_hash(self.route)
        self.route["route_id"] = route_id_from_hash(self.route["route_hash"])
        self.route_path = self.root / (self.route["route_id"] + ".json")
        self.route_path.write_text(json.dumps(self.route))
        self.outcome_path = self.route_path.with_suffix(".outcome.json")
        self.scan = processes.ProcessTableScan({}, {})
        self.enterContext(patch.object(processes, "_attempt_process_quiescence_impl",
            return_value=processes.ProcessQuiescence("quiescent", "fixture-leader-gone")))
        self.enterContext(patch.multiple(processes,
            attempt_scan_namespace_authority=lambda _: True,
            local_identity_namespace_authority=lambda _: True,
            process_start_ticks=lambda _: None,
            scan_process_table=lambda: self.scan))

    def row(self, name, *, route=True, **metadata):
        row = dict(attempt_id=f"att-{name}-{uuid4().hex[:8]}", harness="codex",
                   parent_sid=self.identity["session_id"], parent_harness="codex",
                   parent_attempt_id="att-fixture-parent", pid="424242", pid_start="2",
                   note="completed-marker", failure_class="pass")
        if route:
            row.update(route_id=self.route["route_id"], route_hash=self.route["route_hash"],
                       route_file=str(self.route_path), route_node="execute")
        return {**row, **metadata}

    def fields(self, status, row):
        return ["2026-12-02T00:00:00Z", status, str(self.root), str(self.root), "fixture",
                ",".join(f"{key}={value}" for key, value in row.items())]

    def write_registry(self, text):
        # As the dispatch writer does it: a new file. Written in place, two contents of one size
        # within a kernel clock tick have the same stat, which the registry cache reads as unchanged.
        replacement = self.jobs.with_name("jobs.write")
        replacement.write_text(text)
        replacement.replace(self.jobs)

    def write_rows(self, *entries):
        self.write_registry("".join("\t".join(self.fields(status, row)) + "\n"
                                    for status, row in entries))

    def stamp_delivery(self, row):
        row["parent_completion_delivery"] = "codex-managed-gateway"
        row.update(dispatch._delivery_intent_values(self.fields("done", row), row))

    def create_delivery(self, row):
        recipient, delivery_id, attempt = row["parent_sid"], row["delivery_id"], row["attempt_id"]
        delivery.create(self.root, recipient_kind=row["delivery_recipient_kind"],
                        recipient_key=recipient, delivery_id=delivery_id, session_generation="",
                        session_generation_supported="0", attempt_ids=[attempt],
                        parent_attempt_id=row["parent_attempt_id"], route_id=row["route_id"],
                        route_node=row["route_node"], receipt=dispatch._terminal_delivery_receipt(row),
                        receipt_digest=row["delivery_receipt_digest"],
                        row_revisions={attempt: row["delivery_row_revision"]})
        return delivery.record_path(self.root, recipient, delivery_id)

    def prune_delivery(self, row, path):
        identity = self.root, row["parent_sid"], row["delivery_id"]
        delivery.claim(*identity, claim_owner="fixture", lease_seconds=30)
        delivery.ack(*identity, acked_by="fixture")
        self.assertEqual(delivery._prune_record(path, path.stat().st_mtime, None, blocking=True),
                         "pruned")
        return delivery.tombstone_path(path)

    def ready(self, *, executor=None, include_parent=True, retiring=False, session_id=None, jobs=None):
        session_id = session_id or self.identity["session_id"]
        with processes.process_table_scan_scope(fresh=True):
            work, state = obligations.bound_work_for_pane(
                self.identity["pane"], "codex", session_id, jobs=jobs or self.jobs,
                execution_attempt_ids=(executor,) if executor else (), include_parent=include_parent,
                retiring=retiring)
        if not retiring:
            self.assertEqual(state, "observed")
            self.assertTrue(work)
        return obligations.pane_readiness(
            server="default", pane=self.identity["pane"], harness="codex",
            session_id=session_id, pid_birth="424242:2", identity_verified=True,
            native_turn="idle", bound_work=work, bindings_state=state,
            purpose="retire" if retiring else "completion")

    def cancelled_row(self):
        return self.row("cancelled", note=parent_close.NOTE, failure_class="cancelled",
                        parent_close_requested="1", parent_close_settled="1",
                        parent_close_route_id=self.route["route_id"],
                        parent_close_route_hash=self.route["route_hash"])

    def close_intent(self, row):
        ledger = WorkflowLedger(self.route["route_id"], self.route["route_hash"], jobs=self.jobs)
        ledger._append({**self.route, "evidence": {"parent_close": {
            "route": self.route, "attempts": [row["attempt_id"]]}}})
        return ledger

    def close_result(self, ledger):
        ledger._append({**self.route, "evidence": {"parent_close_result": {"state": "cancelled"}}})

    def closed_pass(self, row):
        self.outcome_path.write_text(json.dumps({**self.route, "terminal_gate_proven": True,
                                                "terminal_owner_attempt_id": row["attempt_id"]}))

    def assert_refused(self, state, blockers, detail, *, reason=None):
        duty = {"id": "retire-fixture", "state": "pending", "intent": {"identity": self.identity}}
        store = SimpleNamespace(get=lambda _: duty, update=lambda *a, **kw: None)
        stdout, stderr = io.StringIO(), io.StringIO()
        with processes.process_table_scan_scope(fresh=True), \
                patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}), \
                patch.object(dispatch, "resolve_dispatch_state_root", return_value=self.root), \
                patch.object(obligations, "ObligationStore", return_value=store), \
                patch.object(obligations, "execution_attempts_for_processes", return_value=()), \
                patch.multiple(steward, _herdr_missing=lambda: False,
                    _retire_target=lambda _: ("idle", self.identity, 0, None),
                    _retire_handover=lambda *a, **kw: "none",
                    _retire_subject_state=lambda _: "present",
                    _native_opencode_turn=lambda *_a, **_kw: None, _record=lambda **_kw: None,
                    _retire_foreground=unittest.mock.Mock(side_effect=AssertionError("exit reached")),
                    _pane_send=unittest.mock.Mock(side_effect=AssertionError("key sent")),
                    _close_pane=unittest.mock.Mock(side_effect=AssertionError("pane closed"))), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = steward.cmd_retire(argparse.Namespace(target="fixture", _resume_request_id=duty["id"]))
        self.assertEqual(code, 0)
        reason = reason or f"bound-registered-work-{state}"
        self.assertEqual(stdout.getvalue(),
                         f"retired=false reason={reason} agent=codex name=fixture "
                         "pane=w1:pFixture pending=true request_id=retire-fixture detail="
                         f"{detail}\n")
        self.assertEqual(stderr.getvalue(),
                         "".join(f"attempt={row['attempt_id']} route={row.get('route_id', '-')} "
                                 f"reason={reason}\n" for row, reason in blockers),
                         f"\nretire console:\n{stderr.getvalue()}{stdout.getvalue()}")

    def test_retire_refuses_a_live_process_on_a_closed_route(self):
        active = self.row("live")
        self.closed_pass(active)
        self.scan = processes.ProcessTableScan({active["attempt_id"]: ((424243, "30", "S"),)}, {})
        self.write_rows(("done", active))
        self.assert_refused("pending", [(active, "registered-process-live")],
                            "이 세션이 맡긴 일의 프로세스가 아직 실행 중입니다")

    def test_what_goes_on_without_its_window(self):
        told = {"parent_completion_delivery": "codex-native-queue"}
        owner, stage = self.row("owner", **told), self.row("stage", parent_completion_delivery="parent-runtime-supervised")
        alone = self.row("alone", route=False, route_id="rt-other", **told)
        working = self.row("working", parent_completion_delivery="parent-runtime-supervised", dispatch_depth="2",
                           parent_attempt_id=owner["attempt_id"])
        polled = self.row("polled", route=False, parent_completion_delivery="poll-fallback")
        live = lambda *rows: processes.ProcessTableScan(  # noqa: E731
            {row["attempt_id"]: ((424243, "30", "S"),) for row in rows}, {})
        for name, rows, running, held in (
                ("a running owner and its last stage", (owner, stage), (owner,), ()),
                ("a route that nothing runs of", (owner, stage), (), ()),
                ("a stage that runs for its owner", (owner, working), (working,), ()),
                ("one that runs beside one that rests", (owner, alone), (alone,), ()),
                ("work whose end is told to nobody", (polled,), (polled,), (polled,))):
            with self.subTest(name):
                self.scan = live(*running)
                self.write_rows(*(("open", row) for row in rows))
                with processes.process_table_scan_scope(fresh=True):
                    work, _state = obligations.bound_work_for_pane(
                        self.identity["pane"], "codex", self.identity["session_id"], jobs=self.jobs, retiring=True)
                waits, going = obligations.without_window(work)
                self.assertLessEqual({item.attempt_id for item in waits}, {row["attempt_id"] for row in held})
                self.assertEqual(bool(waits), bool(held), work)
                self.assertLessEqual({row["attempt_id"] for row in running if row not in held}, {item.attempt_id for item in going})
                self.assertEqual(len(waits) + len(going), len(work))
                self.assertTrue(work)

    def test_work_whose_process_cannot_be_read_stays_where_its_end_is_told(self):
        for carrier, goes in (("codex-native-queue", True), ("poll-fallback", False)):
            with self.subTest(carrier=carrier), patch.object(processes, "_attempt_process_quiescence_impl",
                    return_value=processes.ProcessQuiescence("unverifiable", "process-identity-missing")):
                self.write_rows(("open", self.row("unseen", note="-", failure_class="-", parent_completion_delivery=carrier)))
                with processes.process_table_scan_scope(fresh=True):
                    work, _state = obligations.bound_work_for_pane(
                        self.identity["pane"], "codex", self.identity["session_id"], jobs=self.jobs, retiring=True)
                self.assertEqual([(item.reason, item.process) for item in work], [("registered-route-open", "unverifiable")])
                self.assertEqual([len(part) for part in obligations.without_window(work)], [0, 1] if goes else [1, 0])

    def test_work_registered_and_never_launched_rests(self):
        for carrier in ("poll-fallback", "codex-native-queue"):
            with self.subTest(carrier=carrier), patch.object(processes, "_attempt_process_quiescence_impl", REAL_QUIESCENCE):
                self.jobs.unlink(missing_ok=True)
                row = self.row("registered", attempt_schema_version="2", dispatch_depth="1", transport="headless",
                               execution_surface="registered-headless", registered_worker="1", launch_fence="registry-v1",
                               fallback_hop="same-harness-headless", parent_completion_delivery=carrier)
                for key in ("pid", "pid_start", "note", "failure_class"):
                    del row[key]
                self.assertTrue(dispatch.claim_attempt_row(
                    self.jobs, row["attempt_id"], "\t".join(self.fields("open", row)), launch=False))
                with processes.process_table_scan_scope(fresh=True):
                    work, _state = obligations.bound_work_for_pane(
                        self.identity["pane"], "codex", self.identity["session_id"], jobs=self.jobs, retiring=True)
                self.assertEqual([(item.reason, item.process) for item in work], [("registered-route-open", "quiescent")])
                self.assertEqual([len(part) for part in obligations.without_window(work)], [0, 1])

    def test_a_row_that_stays_is_told_by_its_own_facts_whatever_its_route_says(self):
        """Every mix of what a row may show: whether it runs, its result, its route, and who is told."""
        seen = set()
        for process in ("live", "ended", "never started", "taken up and not seen"):
            for result in ("", "unread", "unknown") if process == "ended" else ("",):
                for route in ("open", "open, a newer row", "closed", "gone", "none"):
                    for told in (True, False):
                        with self.subTest(process=process, result=result, route=route, told=told):
                            self.outcome_path.unlink(missing_ok=True)
                            self.route_path.write_text(json.dumps(self.route))
                            never = {"launch_claimed": "0"}
                            carrier, other = ({"parent_completion_delivery": name} for name in (
                                ("codex-native-queue", "codex-managed-gateway")[::1 if told else -1]))
                            row = self.row("this", route=route != "none", **carrier)
                            status = "done" if process == "ended" else "open"
                            if process == "live":
                                self.scan = processes.ProcessTableScan({row["attempt_id"]: ((424243, "30", "S"),)}, {})
                            elif process != "ended":
                                for key in ("pid", "pid_start", "note", "failure_class"):
                                    del row[key]
                                row.update(never if process == "never started" else {"launch_claimed": "1"})
                            if result == "unknown":
                                row["delivery_intent"] = "1"
                            elif result == "unread":
                                row.update({"route_id": "rt-none", "route_node": "execute"} if route == "none" else {})
                                row.update(dispatch._delivery_intent_values(self.fields("done", row), row))
                                self.create_delivery(row).stat()
                            newer = self.row("newer", **other)      # what it is told says nothing of this one
                            for key in ("pid", "pid_start", "note", "failure_class"):
                                del newer[key]
                            rows = [(status, row)] + ([("open", {**newer, **never})] if route == "open, a newer row" else [])
                            self.write_rows(*rows)
                            if route == "closed":
                                self.closed_pass(row)
                            elif route == "gone":
                                self.route_path.unlink()
                            quiescence = (REAL_QUIESCENCE if status == "open" and process != "live" else
                                          lambda *_a, **_k: processes.ProcessQuiescence("quiescent", "fixture"))
                            with patch.object(processes, "_attempt_process_quiescence_impl", quiescence), \
                                    processes.process_table_scan_scope(fresh=True):
                                work, state = obligations.bound_work_for_pane(
                                    self.identity["pane"], "codex", self.identity["session_id"], jobs=self.jobs, retiring=True)
                            self.scan = processes.ProcessTableScan({}, {})
                            self.assertEqual(state, "observed")
                            held, going = obligations.without_window(work)
                            runs = process in ("live", "taken up and not seen")
                            stays = result != "unknown" and (told or not runs and not result)
                            mine = [item for item in work if item.attempt_id == row["attempt_id"]]
                            self.assertEqual([item for item in held if item.attempt_id == row["attempt_id"]], [] if stays else mine)
                            self.assertEqual([item for item in going if item.attempt_id != row["attempt_id"]],
                                             [item for item in work if item.attempt_id != row["attempt_id"]])
                            if runs or result:
                                self.assertTrue(mine)
                            for item in work:                    # a retire waits for each of them, as it did
                                self.assertNotEqual(obligations.completion_readiness(item).state, "ready")
                            seen.update((item.reason, stays) for item in mine)
        self.assertEqual({reason for reason, _stays in seen}, {
            "registered-process-live", "registered-process-unknown", "registered-route-open", "registered-route-unknown",
            "registered-delivery-unread", "registered-delivery-unknown"})

    def test_a_result_nobody_read_stays_only_when_it_is_brought_after_the_window(self):
        for carrier, follows in (("codex-native-queue", True), ("codex-managed-gateway", False)):
            with self.subTest(carrier=carrier):
                row = self.row("unread", note="completed-marker")
                row["parent_completion_delivery"] = carrier
                row.update(dispatch._delivery_intent_values(self.fields("done", row), row))
                self.closed_pass(row)
                self.write_rows(("done", row))
                self.create_delivery(row)
                with processes.process_table_scan_scope(fresh=True):
                    work, _state = obligations.bound_work_for_pane(
                        self.identity["pane"], "codex", self.identity["session_id"], jobs=self.jobs, retiring=True)
                self.assertEqual([item.reason for item in work], ["registered-delivery-unread"])
                self.assertEqual([len(part) for part in obligations.without_window(work)], [0, 1] if follows else [1, 0])

    def test_one_answer_about_a_window_is_one_look(self):
        # Every row stated the session ledgers twice and walked /proc by itself: 43 rows took 10 s,
        # several times over before a window closed (12-30).
        looks = []
        for total in (3, 9):
            self.write_rows(*[("done", self.row(f"child-{index}")) for index in range(total)])
            with patch.object(handover, "_lineage_signature", wraps=handover._lineage_signature) as stated, \
                    patch.object(processes, "scan_process_table", side_effect=lambda: self.scan) as walked, \
                    patch.object(dispatch, "resolve_dispatch_state_root", return_value=self.root), \
                    patch.object(obligations, "execution_attempts_for_processes", return_value=()):
                def answer():
                    return steward._pane_readiness(
                        "fixture", "idle", expected_pane=self.identity["pane"],
                        expected_sid=self.identity["session_id"], purpose="retire",
                        target_observation=("idle", self.identity))
                self.assertEqual(answer().state, "pending")
                self.assertEqual(walked.call_count, 1)
                stated.reset_mock()
                self.assertEqual(answer().state, "pending")
                self.assertEqual(walked.call_count, 2, "the next answer looks again")
                looks.append(stated.call_count)
        self.assertEqual(looks[0], looks[1])

    def test_retire_refuses_an_open_route_with_a_quiescent_process(self):
        row = self.row("wait")
        self.write_rows(("open", row))
        self.assert_refused("pending", [(row, "registered-route-open")],
                            "이 세션이 맡긴 route가 아직 열려 있어 답이나 실행을 기다립니다")

    def arm_capacity(self, owner, spawn=lambda *_a, **_kw: None):
        pause = dict(state="waiting-capacity", reason="owner-capacity-wait",
                     required_action="resume-after-capacity", route_id=owner["route_id"],
                     source_attempt_id=owner["attempt_id"], retry_at="2026-12-02T00:02:00Z")
        now = capacity._epoch("2026-12-02T00:00:00Z")
        with patch.object(capacity, "end_with_test", side_effect=lambda child: child):
            armed = capacity.arm(pause, self.route_path, self.jobs, spawn=spawn, now=lambda: now)
        if armed and armed.get("state") in {"armed", "already-armed"}:
            # The fake spawn starts no process; this fixture's armed timer is
            # the live one the retire check waits for.
            patcher = patch.object(capacity, "_record_runner_alive", return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        return armed

    def autoclose_route(self):
        self.outcome_path.write_text(json.dumps({**self.route, "terminal_gate_proven": False,
                                                "autoclose": {"reason": "fixture-stale-route"}}))

    def test_retire_waits_for_armed_capacity_resume_on_an_autoclosed_route(self):
        owner = self.row("capacity", worker_type="owner", note="dead-capacity",
                         failure_class="capacity", launch_started="1")
        stage = self.row("stage", parent_sid="sid-owner", worker_type="review", dispatch_depth="2")
        self.write_rows(("done", owner), ("done", stage))
        record_path = Path(self.arm_capacity(owner)["record"])
        record = json.loads(record_path.read_text())
        self.assertEqual(record["state"], "armed")
        self.assertEqual(self.ready(retiring=True).state, "pending")
        self.autoclose_route()
        self.assertFalse(capacity._route_finished(record))
        self.assert_refused("pending", [(owner, "registered-route-open")],
                            "이 세션이 맡긴 route가 아직 열려 있어 답이나 실행을 기다립니다")
        for change in ({"state": "resumed"}, {"jobs": str(self.root / "other-jobs.log")},
                       {"route_file": str(self.root / "other-route.json")}):
            with self.subTest(change=change):
                record_path.write_text(json.dumps({**record, **change}))
                self.assertEqual(self.ready(retiring=True).state, "ready")
        record_path.write_text(json.dumps(record))
        self.closed_pass(owner)
        self.assertTrue(capacity._route_finished(record))
        self.assertEqual(self.ready(retiring=True).state, "ready")

    def test_proven_completion_takes_precedence_over_a_damaged_capacity_timer(self):
        owner = self.row("closed-capacity", worker_type="owner")
        self.write_rows(("done", owner))
        self.closed_pass(owner)
        self.assertEqual(self.ready(retiring=True).state, "ready")
        record_path = Path(self.arm_capacity(owner)["record"])
        self.assertTrue(capacity._route_finished(json.loads(record_path.read_text())))
        record_path.write_text("{")
        self.assertEqual(self.ready(retiring=True).state, "ready")
        self.autoclose_route()
        self.assertEqual(self.ready(retiring=True).blockers,
                         ((owner["attempt_id"], owner["route_id"], "registered-route-unknown"),))

    def test_failed_capacity_spawn_leaves_no_retire_obligation_until_retry(self):
        owner = self.row("capacity-spawn", worker_type="owner", note="dead-capacity",
                         failure_class="capacity", launch_started="1")
        self.write_rows(("done", owner))
        self.autoclose_route()
        with self.assertRaisesRegex(BlockingIOError, "fixture spawn"):
            self.arm_capacity(owner, spawn=unittest.mock.Mock(
                side_effect=BlockingIOError(errno.EAGAIN, "fixture spawn")))
        self.assertEqual(self.ready(retiring=True).state, "ready")
        self.assertEqual(self.arm_capacity(owner)["state"], "armed")
        self.assertEqual(self.ready(retiring=True).state, "pending")

    def test_retire_refuses_an_open_blocked_owner_even_when_acked(self):
        owner = self.row("owner-blocked", note="dead-worker-blocked", failure_class="blocked",
                         worker_type="owner")
        self.stamp_delivery(owner)
        self.create_delivery(owner)
        identity = self.root, owner["parent_sid"], owner["delivery_id"]
        delivery.claim(*identity, claim_owner="fixture", lease_seconds=30)
        delivery.ack(*identity, acked_by="fixture")
        # A later stage row must not hide the owner still waiting for an answer.
        stage = self.row("stage", parent_sid="sid-owner")
        self.write_rows(("done", owner), ("done", stage))
        self.assertEqual(self.ready().state, "ready")
        self.assert_refused("pending", [(owner, "registered-route-open")],
                            "이 세션이 맡긴 route가 아직 열려 있어 답이나 실행을 기다립니다")

    def test_retire_holds_committed_delivery_before_materialization_until_pruned(self):
        row = self.row("unread", note="dead-worker-blocked", failure_class="blocked")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        self.closed_pass(row)
        self.assert_refused("pending", [(row, "registered-delivery-unread")],
                            "이 세션이 아직 받지 않은 결과가 있습니다")
        path = completion.materialize_pending_delivery(self.jobs, self.fields("done", row))
        self.assertIsNotNone(path)
        self.assert_refused("pending", [(row, "registered-delivery-unread")],
                            "이 세션이 아직 받지 않은 결과가 있습니다")
        identity = self.root, row["parent_sid"], row["delivery_id"]
        delivery.claim(*identity, claim_owner="fixture", lease_seconds=30)
        delivery.ack(*identity, acked_by="fixture")
        self.assertEqual(self.ready(retiring=True).state, "ready")
        read = delivery.read

        def prune_before_read(*args):
            self.assertEqual(delivery._prune_record(path, path.stat().st_mtime, None, blocking=True),
                             "pruned")
            return read(*args)

        with patch.object(delivery, "read", side_effect=prune_before_read):
            self.assertEqual(self.ready(retiring=True).state, "ready")
        tombstone = delivery.tombstone_path(path)
        legacy = json.loads(tombstone.read_text())
        del legacy["terminal_state"]
        for raw in (json.dumps(legacy), "{"):
            with self.subTest(raw=raw):
                tombstone.write_text(raw)
                self.assertFalse(completion.materialize_backstop_due(*identity))
                with self.assertRaisesRegex(delivery.PendingDeliveryError, "record-pruned"):
                    completion.materialize_pending_delivery(self.jobs, self.fields("done", row))
                self.assertIsNone(delivery.read(*identity))
                self.assertEqual(self.ready(retiring=True).state, "ready")

    def terminal_fixture(self):
        spec = importlib.util.spec_from_file_location(
            "retire_terminal_fixture", Path(__file__).with_name("dispatch_terminal_commit.test.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fixture = module.OwnerTerminalPlacementReplayTest()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_retire_refuses_forward_owner_delivery_before_the_queue_exists(self):
        fixtures = self.terminal_fixture()
        def close_before_checkpoint(*args, **kwargs):
            terminal._default_close_route(*args, **kwargs)
            raise RuntimeError("interrupted before recording the close checkpoint")

        for interruption, checkpoint in (("", "claimed"), ("close-after", "route-closed"),
                                         ("finalize-after", "producer-finalized")):
            with self.subTest(checkpoint=checkpoint):
                fixture, _, route, path, jobs, owner, _, metadata = fixtures._settled(
                    "codex", "owner-report.md")
                request = terminal.TerminalCommitRequest(path, owner, jobs, fixture.root)
                services = (terminal.TerminalCommitServices(crash_after=interruption) if interruption
                            else terminal.TerminalCommitServices(close_route=close_before_checkpoint))
                result = terminal.settle_terminal_commit(request, services)
                self.assertEqual(result.result, "recoverable", result)
                self.assertTrue(json.loads(path.with_suffix(".outcome.json").read_text())[
                    "terminal_gate_proven"])
                state = terminal.owner_completion_state(jobs, "done", metadata)
                self.assertEqual((state.state, state.reason), ("pending", checkpoint))
                self.assertEqual(metadata["delivery_intent"], "1")
                recipient, delivery_id = metadata["parent_sid"], metadata["delivery_id"]
                identity = jobs.parent, recipient, delivery_id
                self.assertTrue(completion.materialize_backstop_due(*identity))
                self.assertEqual(self.ready(retiring=True, session_id=recipient, jobs=jobs).blockers,
                                 ((owner, route["route_id"], "registered-delivery-unread"),))
                self.assertIsNotNone(completion.materialize_after_terminal_close(jobs, owner))
                self.assertEqual(delivery.read(*identity)["state"], "pending")
                self.assertEqual(self.ready(retiring=True, session_id=recipient, jobs=jobs).state, "pending")
                delivery.claim(*identity, claim_owner="fixture", lease_seconds=30)
                delivery.ack(*identity, acked_by="fixture")
                self.assertEqual(self.ready(retiring=True, session_id=recipient, jobs=jobs).state, "ready")

    def test_retire_held_finalize_only_waits_for_actual_unread_supervision(self):
        _, jobs, request, bad, metadata = self.terminal_fixture()._invalid_output_owner()
        recipient = metadata["parent_sid"]
        owner = metadata["attempt_id"]
        result = terminal.settle_terminal_commit(request)
        self.assertEqual(result.result, "needs-owner", result)
        state = terminal.owner_completion_state(jobs, "done", metadata)
        self.assertEqual((state.state, state.reason), ("blocked", "producer-finalize-refused"))
        self.assertIsNone(completion.materialize_after_terminal_close(jobs, owner))
        self.assertIsNone(completion.materialize_pending_delivery(
            jobs, completion.exact_attempt_row(jobs, owner).raw.split("\t")))
        notice, = supervision.materialize(jobs, {owner}, reason="workflow-completion-pending")
        self.assertEqual(self.ready(retiring=True, session_id=recipient, jobs=jobs).state, "pending")
        identity = jobs.parent, recipient, notice["delivery_id"]
        delivery.claim(*identity, claim_owner="fixture", lease_seconds=30)
        delivery.ack(*identity, acked_by="fixture")
        self.assertEqual(self.ready(retiring=True, session_id=recipient, jobs=jobs).state, "ready")
        bad.rename(bad.with_name("good-name.txt"))
        self.assertEqual(self.ready(retiring=True, session_id=recipient, jobs=jobs).state, "pending")
        self.assertIsNotNone(completion.materialize_after_terminal_close(jobs, owner))

    def test_retire_claim_cannot_publish_through_a_proven_close_of_another_result(self):
        # A proven close that names no completion goes on when it took this same result
        # (`parent_read_ack.test.py`); over another execution's result it is a conflict nobody waits for.
        fixture, _, route, path, jobs, owner, _, metadata = self.terminal_fixture()._settled(
            "codex", "owner-report.md")
        request = terminal.TerminalCommitRequest(path, owner, jobs, fixture.root)
        held = terminal.settle_terminal_commit(
            request, terminal.TerminalCommitServices(crash_after="claim-after"))
        self.assertEqual(held.result, "recoverable", held)
        self.assertEqual(terminal.owner_completion_state(jobs, "done", metadata).reason, "claimed")
        outcome, written = terminal._route_module().close_route(route, path, allow_unproven=False, jobs=jobs)
        self.assertTrue(written)
        self.assertTrue(outcome["terminal_gate_proven"])
        self.assertNotIn("terminal_commit_id", outcome)
        for row in outcome["terminal_gates"].values():
            row["marker_digest"] = "0" * 64
        path.with_suffix(".outcome.json").write_text(json.dumps(outcome))
        retry = terminal.settle_terminal_commit(request)
        self.assertIn("route-close-outcome-conflict", retry.detail)
        state = terminal.owner_completion_state(jobs, "done", metadata)
        self.assertEqual((state.state, state.reason), ("blocked", "route-close-outcome-conflict"))
        self.assertIsNone(completion.materialize_after_terminal_close(jobs, owner))
        self.assertEqual(self.ready(retiring=True, session_id=metadata["parent_sid"], jobs=jobs).state,
                         "ready")

    def claimed_owner_with_unproven_close(self, signatures):
        from capability_route_close import close_route

        fixture, _, route, path, jobs, owner, _, metadata = self.terminal_fixture()._settled(
            "codex", "owner-report.md")
        request = terminal.TerminalCommitRequest(path, owner, jobs, fixture.root)
        interrupted = terminal.settle_terminal_commit(
            request, terminal.TerminalCommitServices(crash_after="claim-after"))
        self.assertEqual(interrupted.result, "recoverable", interrupted)
        claim_path = terminal._commit_state_path(request)
        claim = json.loads(claim_path.read_text())
        self.assertEqual(claim["state"], "claimed")
        with patch("capability_route_close.terminal_gate_observation",
                   return_value={"report": {"passed": False, "reason": "completion-attempt-not-current"}}):
            outcome, created = close_route(route, path, jobs=jobs, **signatures(claim))
        self.assertTrue(created)
        self.assertIs(outcome["terminal_gate_proven"], False)
        return request, metadata, claim_path, path.with_suffix(".outcome.json")

    def test_retire_waits_for_the_notice_but_not_the_conflicting_historical_close(self):
        request, metadata, claim_path, outcome_path = self.claimed_owner_with_unproven_close(
            lambda claim: dict(terminal_commit_id=claim["terminal_commit_id"],
                               expected_owner_attempt_id="att-other-owner"))
        jobs, owner, recipient = request.jobs, request.owner_attempt_id, metadata["parent_sid"]
        output_key = jobs.parent, recipient, metadata["delivery_id"]
        self.assertEqual(metadata["delivery_intent"], "1")
        self.assertIsNone(delivery.read(*output_key))
        claim_bytes, outcome_bytes = claim_path.read_bytes(), outcome_path.read_bytes()
        notice, = supervision.materialize(jobs, {owner}, reason="workflow-completion-pending")
        self.assertEqual(self.ready(retiring=True, jobs=jobs, session_id=recipient).state, "pending")
        notice_key = jobs.parent, recipient, notice["delivery_id"]
        delivery.claim(*notice_key, claim_owner="fixture", lease_seconds=30)
        delivery.ack(*notice_key, acked_by="fixture")
        refused = terminal.settle_terminal_commit(request)
        self.assertEqual(refused.detail, "route-close-outcome-conflict")
        self.assertIsNone(completion.materialize_after_terminal_close(jobs, owner))
        self.assertIsNone(completion.materialize_pending_delivery(
            jobs, completion.exact_attempt_row(jobs, owner).raw.split("\t")))
        self.assertEqual(claim_path.read_bytes(), claim_bytes)
        self.assertEqual(outcome_path.read_bytes(), outcome_bytes)
        self.assertIsNone(delivery.read(*output_key))
        state = terminal.owner_completion_state(jobs, "done", metadata)
        self.assertEqual((state.state, state.reason), ("blocked", refused.detail))
        self.assertEqual(self.ready(retiring=True, jobs=jobs, session_id=recipient).state, "ready")
        for raw in ("{", json.dumps({**json.loads(outcome_bytes), "terminal_owner_attempt_id": []})):
            with self.subTest(raw=raw):
                outcome_path.write_text(raw)
                self.assertEqual(terminal.owner_completion_state(jobs, "done", metadata).state, "unknown")
                self.assertEqual(self.ready(retiring=True, jobs=jobs, session_id=recipient).state, "unknown")

    def test_retire_waits_for_matching_and_promotable_historical_closes(self):
        for signed in (True, False):
            with self.subTest(signed=signed):
                request, metadata, _, _ = self.claimed_owner_with_unproven_close(
                    lambda claim: dict(terminal_commit_id=claim["terminal_commit_id"],
                                       expected_owner_attempt_id=claim["owner_attempt_id"],
                                       expected_producer_binding_digest=claim["producer_binding_digest"],
                                       expected_terminal_marker_digest=claim["terminal_marker_digest"])
                    if signed else {})
                jobs, recipient = request.jobs, metadata["parent_sid"]
                self.assertEqual(terminal.owner_completion_state(jobs, "done", metadata).reason, "claimed")
                self.assertEqual(self.ready(retiring=True, jobs=jobs, session_id=recipient).state, "pending")
                self.assertIsNotNone(completion.materialize_after_terminal_close(jobs, request.owner_attempt_id))
                self.assertEqual(delivery.read(jobs.parent, recipient, metadata["delivery_id"])["state"],
                                 "pending")

    def test_retire_treats_malformed_close_signatures_as_unknown(self):
        request, metadata, _, outcome_path = self.claimed_owner_with_unproven_close(
            lambda claim: dict(terminal_commit_id=claim["terminal_commit_id"],
                               expected_owner_attempt_id=claim["owner_attempt_id"],
                               expected_producer_binding_digest=claim["producer_binding_digest"],
                               expected_terminal_marker_digest=claim["terminal_marker_digest"]))
        jobs, owner, recipient = request.jobs, request.owner_attempt_id, metadata["parent_sid"]
        outcome = outcome_path.read_text()
        self.assertEqual(terminal.owner_completion_state(jobs, "done", metadata).reason, "claimed")
        for field, malformed in (
                ("terminal_owner_attempt_id", ""), ("terminal_owner_attempt_id", "att/foreign"),
                ("terminal_owner_attempt_id", None), ("terminal_commit_id", "0" * 64),
                ("terminal_marker_digest", "sha256:short"), ("producer_binding_digest", "sha256:" + "z" * 64)):
            with self.subTest(field=field, malformed=malformed):
                outcome_path.write_text(json.dumps({**json.loads(outcome), field: malformed}))
                self.assertEqual(completion.owner_delivery_admission(jobs, "done", metadata), "unknown")
                self.assertIsNone(completion.materialize_pending_delivery(
                    jobs, completion.exact_attempt_row(jobs, owner).raw.split("\t")))
                self.assertEqual(self.ready(retiring=True, jobs=jobs, session_id=recipient).state, "unknown")
        outcome_path.write_text(json.dumps({**json.loads(outcome), "terminal_owner_attempt_id": ""}))
        self.assertIsNone(completion.materialize_after_terminal_close(jobs, owner))
        self.assertIsNone(delivery.read(jobs.parent, recipient, metadata["delivery_id"]))
        outcome_path.write_text(outcome)
        self.assertIsNotNone(completion.materialize_after_terminal_close(jobs, owner))
        self.assertEqual(delivery.read(jobs.parent, recipient, metadata["delivery_id"])["state"], "pending")

    def replacement_owner(self, source):
        original = source["attempt_id"]
        logical = {"root_route_id": self.route["route_id"], "node": "__owner__"}
        family = replacement._digest(logical)
        successor = "att-" + hashlib.sha256(("replacement:" + family).encode()).hexdigest()[:48]
        claim = {"schema": replacement.SCHEMA, "family_id": family, "logical_node": logical,
                 "original_attempt_id": original, "replacement_attempt_id": successor, "ordinal": 1}
        digest = replacement._digest(claim)
        replacement._reserve_source(self.jobs, original, family)
        replacement._once(replacement._record_path(self.jobs, family), claim)
        source.update(replacement_family_id=family, replacement_attempt_id=successor,
                      replacement_claim_digest=digest)
        return self.row("replacement-target", attempt_id=successor, worker_type="owner",
                        dispatch_depth="1", automatic_retry_of=original, launch_started="1",
                        replacement_original_attempt_id=original, replacement_family_id=family,
                        replacement_claim_digest=digest)

    def _unlaunched_pair(self, *, source_changes=None, target_changes=None, workflow_closed=True,
                         outcome_changes=None, target_status="done"):
        # An OpenCode worker and its accepted retry both failed before launch.
        common = dict(worker_type="owner", dispatch_depth="1", workflow_completion="runtime-v1",
                      parent_completion_delivery="opencode-turn", parent_harness="opencode",
                      launch_outcome="never-launched", note="dead-opencode-runtime-inspection-failed",
                      failure_class="contract")
        source = self.row("original", **common)
        target = self.replacement_owner(source)
        target.update(common)
        target.pop("launch_started")
        for row in (source, target):
            row.pop("pid")
            row.pop("pid_start")
        source.update(source_changes or {})
        target.update(target_changes or {})
        source.update(dispatch._delivery_intent_values(self.fields("done", source), source))
        self.write_rows(("done", source), (target_status, target))
        self.create_delivery(source)
        outcome = dict(route_id=self.route["route_id"], route_hash=self.route["route_hash"],
                       terminal_gate_proven=False, closed_at="2026-12-11T06:44:24Z")
        outcome.update(outcome_changes or {})
        self.outcome_path.write_text(json.dumps(outcome))
        if workflow_closed:
            WorkflowLedger(self.route["route_id"], self.route["route_hash"],
                           jobs=self.jobs).set_workflow_state("CANCELLED")
        self.assertEqual(replacement.recovery_delivery_state(self.jobs, source["attempt_id"]), "accepted")
        return source

    def _check_unlaunched_notice(self, *, resolved=False, **options):
        row = self._unlaunched_pair(**options)
        identity = self.root, row["parent_sid"], row["delivery_id"]
        expected = ({row["attempt_id"]}, set())
        self.assertEqual(obligations._retire_deliveries(self.jobs, [("done", row)]), expected)
        with self.assertRaises(delivery.PendingDeliveryError) as refused:
            delivery.claim(*identity, claim_owner="fixture", lease_seconds=30, jobs=self.jobs)
        record = delivery.read(*identity)
        self.assertIsNone(record.get("acked_by"))
        if resolved:
            self.assertEqual((record["state"], record["expiry_reason"]),
                             ("rejected", "notice-obligation-resolved"))
            expected = (set(), set())
        else:
            self.assertIn("replacement-defer", refused.exception.detail)
            self.assertEqual(record["state"], "pending")
        self.assertEqual(obligations._retire_deliveries(self.jobs, [("done", row)]), expected)

    def test_explicit_close_resolves_the_two_failed_launches_without_ack(self):
        self._check_unlaunched_notice(resolved=True)

    def test_unlaunched_retry_in_an_open_workflow_stays_pending(self):
        self._check_unlaunched_notice(workflow_closed=False)

    def test_automatic_close_keeps_the_unlaunched_notice(self):
        self._check_unlaunched_notice(outcome_changes={"autoclose": True})

    def test_other_route_generation_keeps_the_unlaunched_notice(self):
        self._check_unlaunched_notice(outcome_changes={"route_hash": "sha256:" + "0" * 64})

    def test_a_started_original_keeps_its_notice(self):
        self._check_unlaunched_notice(source_changes={"launch_outcome": "spawned", "launch_started": "1"})

    def test_ambiguous_retry_launch_keeps_the_original_notice(self):
        self._check_unlaunched_notice(target_changes={"launch_outcome": "unknown"})

    def test_conflicting_retry_keeps_the_original_notice(self):
        self._check_unlaunched_notice(target_changes={"terminal_conflict_pending": "1"})

    def test_running_replacement_ends_the_original_notice_and_holds_the_seat_itself(self):
        source = self.row("replaced", worker_type="owner", dispatch_depth="1", note="dead-exact-pid",
                          failure_class="contract", launch_started="1")
        self.stamp_delivery(source)
        self.create_delivery(source)
        target = {**self.replacement_owner(source), "parent_completion_delivery": "codex-managed-gateway"}
        successor, identity = target["attempt_id"], (self.root, source["parent_sid"], source["delivery_id"])
        self.write_rows(("done", source), ("running", target))
        self.scan = processes.ProcessTableScan({successor: ((424243, "30", "S"),)}, {})
        with self.assertRaisesRegex(delivery.PendingDeliveryError, "replacement-launched"):
            delivery.claim(*identity, claim_owner="fixture", lease_seconds=30, jobs=self.jobs)
        record = delivery.read(*identity)
        self.assertEqual((record["state"], record["expiry_reason"]),
                         ("rejected", delivery.REPLACEMENT_LAUNCHED))
        self.assertEqual(self.ready(retiring=True).blockers,
                         ((successor, self.route["route_id"], "registered-process-live"),))

    def test_retire_waits_for_the_replaced_owners_capacity_timer(self):
        import work_start

        source = self.row("capacity-source", worker_type="owner", dispatch_depth="1",
                          note="dead-capacity", failure_class="capacity", launch_started="1")
        self.write_rows(("done", source))
        armed = self.arm_capacity(source)
        target = self.replacement_owner(source)
        self.write_rows(("done", source), ("done", target))
        self.autoclose_route()
        successor = target["attempt_id"]
        self.assertEqual(replacement.effective_attempts(self.jobs, {source["attempt_id"]})[0], {successor})
        record_path = Path(armed["record"])
        record = json.loads(record_path.read_text())
        self.assertEqual(record["state"], "armed")
        self.assertFalse(capacity._route_finished(record))
        self.assertEqual(self.ready(retiring=True).blockers,
                         ((successor, self.route["route_id"], "registered-route-open"),))

        def start(argv, **kwargs):
            self.assertEqual(argv[-4:], ["--route", str(self.route_path), "--jobs", str(self.jobs)])
            receipt = work_start._advance_open(self.route, self.route_path, self.jobs, {}, None, None,
                                               wait=None, interview=None, answers=None, decision=None,
                                               run=None, sleep=None, clock=None)
            return SimpleNamespace(returncode=0, stdout=json.dumps(receipt))

        with patch.object(work_start, "_compose_again", return_value="fixture compose"), \
                patch.object(capacity, "_notify") as notice:
            capacity.run(record_path, now=lambda: capacity._epoch(armed["resume_at"]) + capacity.SLACK_SECONDS,
                         follow=lambda _: None, call=start)
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1]["required_action"], "compose-again")
        self.assertEqual(self.ready(retiring=True).state, "ready")

    def test_retire_keeps_the_source_owner_during_a_replacement_registration(self):
        source = self.row("replacement-source", worker_type="owner", dispatch_depth="1",
                          note="dead-worker-blocked", failure_class="blocked")
        self.stamp_delivery(source)
        self.prune_delivery(source, self.create_delivery(source))
        target = self.replacement_owner(source)
        original, successor = source["attempt_id"], target["attempt_id"]
        self.write_rows(("done", source))
        before = ((original, self.route["route_id"], "registered-route-open"),)
        self.assertEqual(self.ready(retiring=True).blockers, before)
        next_registry = self.root / "jobs.next"
        next_registry.write_text(self.jobs.read_text() + "\t".join(self.fields("open", target)) + "\n")

        observe = registry_cache.registry_view

        def launch_after_candidates(jobs, **kwargs):
            view = observe(jobs, **kwargs)
            if Path(jobs) == self.jobs and next_registry.exists():
                self.assertFalse(view.completion_attempt_records(successor))
                next_registry.replace(self.jobs)
                self.scan = processes.ProcessTableScan({successor: ((424243, "30", "S"),)}, {})
            return view

        with patch.object(registry_cache, "registry_view", side_effect=launch_after_candidates):
            self.assertEqual(self.ready(retiring=True).blockers, before)
        self.assertFalse(next_registry.exists())
        self.assertEqual(replacement.effective_attempts(self.jobs, {original})[0], {successor})
        self.assertEqual(self.ready(retiring=True).blockers,
                         ((successor, self.route["route_id"], "registered-process-live"),))

    def test_retire_finds_unread_delivery_without_a_pointer_on_the_row(self):
        row = self.row("extra", note="dead-worker-blocked", failure_class="blocked")
        self.write_rows(("done", row))
        self.closed_pass(row)
        batch_notice = dict(row)
        self.stamp_delivery(batch_notice)
        self.create_delivery(batch_notice)
        self.assertEqual(self.ready().state, "ready")
        self.assert_refused("pending", [(row, "registered-delivery-unread")],
                            "이 세션이 아직 받지 않은 결과가 있습니다")

    def test_retire_refusal_lists_each_blocker_on_stderr(self):
        active, missing, finished = self.row("live"), self.row("missing", route=False), self.row("ready")
        self.closed_pass(finished)
        self.scan = processes.ProcessTableScan({active["attempt_id"]: ((424243, "30", "S"),)}, {})
        self.write_rows(("open", active), ("done", missing), ("done", finished))
        self.assert_refused("unknown", [(active, "registered-process-live"),
                                        (missing, "registered-route-unknown")],
                            "그 창에 맡긴 일이 아직 열려 있습니다. 그 일이 끝난 뒤 같은 retire를 다시 부르세요")

    def test_retire_refuses_unverifiable_process_or_delivery(self):
        row = self.row("unverifiable")
        self.write_rows(("done", row))
        self.closed_pass(row)
        with patch.object(processes, "_attempt_process_quiescence_impl", return_value=
                          processes.ProcessQuiescence("unverifiable", "fixture-unverifiable")):
            self.assert_refused("unknown", [(row, "registered-process-unknown")],
                                "맡긴 일의 프로세스가 아직 실행 중인지 확인하지 못했습니다")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        path = self.create_delivery(row)
        path.write_text("{")
        self.assert_refused("unknown", [(row, "registered-delivery-unknown")],
                            "이 세션의 결과 전달 기록을 확인하지 못했습니다")

    def test_retire_only_checks_current_attempt_on_open_route(self):
        old = self.row("old", note="dead-worker-blocked", failure_class="blocked")
        current = self.row("current", parent_sid="sid-other")
        self.write_rows(("done", old), ("open", current))
        self.assertEqual(self.ready(retiring=True).state, "ready")
        self.write_rows(("open", current), ("done", old))
        self.assertEqual(self.ready(retiring=True).blockers,
                         ((old["attempt_id"], self.route["route_id"], "registered-route-open"),))
        later = ("\t".join(self.fields("open", current)) + "\n").replace(
            "2026-12-02T", "2026-12-03T", 1)
        older = "\t".join(self.fields("done", old)) + "\n"
        self.write_registry(later + older)
        self.assertEqual(self.ready(retiring=True).state, "ready")

    def test_retire_open_route_cannot_rank_a_row_with_an_unreadable_timestamp(self):
        target = self.row("bad-timestamp")
        sibling = self.row("sibling", parent_sid="sid-other")
        for damaged in (target, sibling):
            with self.subTest(row=damaged["attempt_id"]):
                fields = []
                for status, row in (("done", sibling), ("open", target)):
                    entry = self.fields(status, row)
                    if row is damaged:
                        entry[0] = "unreadable-timestamp"
                    fields.append(entry)
                self.jobs.write_text("".join("\t".join(row) + "\n" for row in fields))
                self.assert_refused("unknown", [(target, "registered-route-unknown")],
                                    "맡긴 route가 아직 열려 있는지 확인하지 못했습니다")
                self.closed_pass(target)
                self.assertEqual(self.ready(retiring=True).state, "ready")
                self.outcome_path.unlink()

    def test_retire_conflicting_attempt_bindings_are_order_independent(self):
        old = self.row("duplicate")
        self.closed_pass(old)
        other_route = {**self.route, "slug": "another-fixture"}
        other_route["route_hash"] = route_hash(other_route)
        other_route["route_id"] = route_id_from_hash(other_route["route_hash"])
        other_path = self.root / (other_route["route_id"] + ".json")
        other_path.write_text(json.dumps(other_route))
        self.write_rows(("done", old), ("done", old))
        self.assertEqual(self.ready(retiring=True).state, "ready")
        for parent in (old["parent_sid"], "sid-other"):
            new = {**old, "route_file": str(other_path), "route_id": other_route["route_id"],
                   "route_hash": other_route["route_hash"], "parent_sid": parent}
            for rows in ((("done", old), ("open", new)), (("open", new), ("done", old))):
                with self.subTest(parent=parent, first=rows[0][0]):
                    self.write_rows(*rows)
                    self.assert_refused("unknown", [], "이 세션에 맡긴 일의 기록을 읽지 못했습니다",
                                        reason="registered-bindings-unavailable")

    def test_retire_refuses_a_malformed_registry_before_exit(self):
        active = self.row("active-with-malformed-neighbor")
        self.write_rows(("open", active))
        with self.jobs.open("a") as stream:
            stream.write("torn\tregistry\trow\n")
        self.assert_refused("unknown", [], "이 세션에 맡긴 일의 기록을 읽지 못했습니다",
                            reason="registered-bindings-unavailable")

    def test_retire_route_free_review_and_verification_use_process_and_delivery(self):
        for worker in ("review", "stage"):
            with self.subTest(worker=worker):
                row = self.row(worker, route=False, worker_type=worker, dispatch_depth="1",
                               transport="headless", registered_worker="1",
                               execution_surface="registered-headless", launch_lifecycle="detached")
                self.stamp_delivery(row)
                self.write_rows(("done", row))
                path = completion.materialize_pending_delivery(self.jobs, self.fields("done", row))
                self.assertIsNotNone(path)
                self.assert_refused("pending", [(row, "registered-delivery-unread")],
                                    "이 세션이 아직 받지 않은 결과가 있습니다")
                self.prune_delivery(row, path)
                self.assertEqual(self.ready(retiring=True).state, "ready")
                self.write_rows(("open", row))
                self.assertNotEqual(self.ready(retiring=True).state, "ready")
                self.write_rows(("done", {**row, "route_hash": self.route["route_hash"]}))
                self.assertEqual(self.ready(retiring=True).blockers,
                                 ((row["attempt_id"], "", "registered-route-unknown"),))

    def test_retire_open_owner_keeps_route_through_later_stages_and_handover(self):
        owner_session = "sid-owner"
        compiler = owner_route_binding.ROUTE
        stamp = self.fields("open", {})[0]
        nested = dict(parent_harness="claude", parent_transport="headless",
                      parent_sandbox=compiler.WRAPPER_PARENT_SANDBOXES["claude"][0],
                      child_harness="codex", launch_authority="conductor", status="supported",
                      probe_source="fixture-probe", probe_time=stamp, failure_class="",
                      checked_worktree=str(self.root), failure_scope="none", codex_command="ok",
                      retry_on_isolated_worktree=0)
        self.route = compiler.compose_route(
            capability="autopilot-code", capability_mode="dev", shape="staged",
            graph="execute,test,report", slug="fixture-staged", cwd=self.root,
            artifact_root=self.root, spec_read="fixture", unassigned=True,
            dispatch_evidence={"tuples": [nested]}, jobs=self.jobs)
        self.route_path = self.root / (self.route["route_id"] + ".json")
        self.outcome_path = self.route_path.with_suffix(".outcome.json")
        self.route_path.write_text(json.dumps(self.route))
        owner = self.row("route-owner", route=False, worker_type="owner", dispatch_depth="1",
                         owner_route_file=str(self.route_path), owner_route_id=self.route["route_id"],
                         owner_route_hash=self.route["route_hash"], session_id=owner_session,
                         workflow_completion="runtime-v1", launch_started="1", registered_worker="1",
                         execution_surface="registered-headless", transport="headless")
        stage = self.row("other-stage", parent_sid=owner_session,
                         parent_attempt_id=owner["attempt_id"], dispatch_depth="2", worker_type="stage")
        expected = ((owner["attempt_id"], self.route["route_id"], "registered-route-open"),)
        self.write_rows(("open", owner), ("done", stage))
        binding, state = owner_route_binding.resolve_owner_route_lifecycle(
            self.jobs, owner_attempt_id=owner["attempt_id"])
        self.assertEqual((binding.route_id, state),
                         (self.route["route_id"], "owner-route-launch-binding"))
        self.assertEqual(self.ready(retiring=True).blockers, expected)
        self.write_rows(("open", owner), ("open", stage))
        self.scan = processes.ProcessTableScan({stage["attempt_id"]: ((424243, "30", "S"),)}, {})
        self.assertEqual(self.ready(retiring=True).blockers, expected)
        self.scan = processes.ProcessTableScan({}, {})
        self.write_rows(("done", owner), ("done", {**stage, "worker_type": "review"}))
        self.assertEqual(self.ready(retiring=True).blockers, expected)
        successor = "sid-clear-successor"
        ledger = session_tidy.state_root() / "sessions" / "fixture-handover.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({
            "ts": 2, "harness": "codex", "sid": successor, "event": "handover",
            "from": {"harness": "codex", "sid": self.identity["session_id"]},
            "bindings": [handover.binding_of(self.jobs, owner)], "source": "clear",
        }) + "\n")
        self.assertEqual(self.ready(retiring=True, session_id=successor).blockers, expected)
        self.assertEqual(self.ready(retiring=True).state, "ready")

    def test_a_stage_goes_with_its_owner_only_when_that_owner_reads_as_handed_on(self):
        owner = self.row("moved-owner", worker_type="owner", dispatch_depth="1", workflow_completion="runtime-v1")
        stage = self.row("moved-stage", worker_type="stage", dispatch_depth="2",
                         parent_attempt_id=owner["attempt_id"])
        leg = self.row("own-leg", route=False, worker_type="stage", dispatch_depth="1")
        self.scan = processes.ProcessTableScan(
            {row["attempt_id"]: ((424243, "30", "S"),) for row in (owner, stage, leg)}, {})

        def held(session_id=None):
            ready = self.ready(retiring=True, session_id=session_id)
            return ready.state, {attempt for attempt, _route, _reason in ready.blockers}

        def rows(*entries):
            self.write_rows(*(("open", entry) for entry in entries))
        team, successor = {owner["attempt_id"], stage["attempt_id"]}, "sid-took-over"
        rows(owner, stage)
        self.assertEqual(held(), ("pending", team), "not handed on")
        ledger = session_tidy.state_root() / "sessions" / "fixture-handover.jsonl"
        ledger.parent.mkdir(parents=True)

        def handed(*targets):
            ledger.write_text("".join(json.dumps({
                "ts": 2, "harness": "codex", "sid": target, "event": "handover", "source": "clear",
                "from": {"harness": "codex", "sid": self.identity["session_id"]},
                "bindings": [handover.binding_of(self.jobs, owner)]}) + "\n" for target in targets))
        handed(successor)
        self.assertEqual((held(), held(successor)), (("ready", set()), ("pending", team)))
        rows(owner, stage, leg)
        self.assertEqual(held(), ("pending", {leg["attempt_id"]}), "a leg without an owner is still its own session's")
        for name, entries in (("missing", (stage,)), ("two different rows", (owner, {**owner, "note": "other"}, stage)),
                              ("of another session", ({**owner, "parent_sid": "sid-other"}, stage))):
            with self.subTest(owner=name):
                rows(*entries)
                self.assertEqual(held(), ("pending", {stage["attempt_id"]}))
        rows(owner, stage)
        handed(successor, "sid-also-took-over")
        self.assertEqual(held()[0], "unknown", "two takers: nobody's yet, so the window stays")
        ledger.unlink()
        ledger.mkdir()
        self.assertEqual(held()[0], "unknown", "the hand-off record cannot be read")

    def test_closed_pass_with_pruned_parent_delivery_is_ready(self):
        row = self.row("closed-pass")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        self.closed_pass(row)
        path = self.create_delivery(row)
        self.prune_delivery(row, path)
        observed = self.ready()
        self.assertEqual((observed.state, observed.reason), ("ready", "native-turn-ready"))

    def test_pruned_delivery_for_closed_route_without_gate_proof_stays_unknown(self):
        row = self.row("unproven-close")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        self.outcome_path.write_text(json.dumps({**self.route, "terminal_gate_proven": False}))
        self.prune_delivery(row, self.create_delivery(row))
        self.assertEqual(self.ready().state, "unknown")

    def test_failed_attempt_with_pruned_delivery_blocks_watch_but_allows_retire(self):
        row = self.row("blocked", note="dead-worker-blocked", failure_class="blocked")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        self.closed_pass(row)
        self.prune_delivery(row, self.create_delivery(row))
        self.assertEqual(self.ready().state, "unknown")
        self.outcome_path.write_text(json.dumps({**self.route, "terminal_gate_proven": False}))
        self.assertEqual(self.ready(retiring=True).state, "ready")

    def test_missing_or_mismatched_proof_waits_and_current_record_wins(self):
        row = self.row("missing-proof")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        self.closed_pass(row)
        self.assertEqual(self.ready().state, "unknown")
        path = self.create_delivery(row)
        current = path.read_bytes()
        tombstone = self.prune_delivery(row, path)
        proof = json.loads(tombstone.read_text())
        for key, wrong in (("delivery_id", "other-delivery"),
                           ("recipient_digest", delivery.recipient_digest("other-sid")),
                           ("attempt_ids", ["att-other"]),
                           ("attempt_ids", row["attempt_id"]),
                           ("parent_attempt_id", "att-other-parent"),
                           ("terminal_state", "not-required")):
            with self.subTest(key=key, wrong=wrong):
                tombstone.write_text(json.dumps({**proof, key: wrong}))
                self.assertEqual(self.ready().state, "unknown")
        with self.subTest(key="schema", wrong="missing"):
            tombstone.write_text(json.dumps({key: value for key, value in proof.items() if key != "schema"}))
            self.assertEqual(self.ready().state, "unknown")
        tombstone.write_text(json.dumps(proof))
        path.write_bytes(current)
        self.assertEqual(self.ready().state, "pending")
        path.write_text("{")
        self.assertEqual(self.ready().state, "unknown")
        path.unlink()
        self.outcome_path.unlink()
        self.assertEqual(self.ready().state, "unknown")

    def test_settled_parent_cancellation_with_no_remaining_work_is_ready(self):
        row = self.cancelled_row()
        self.write_rows(("done", row))
        self.close_result(self.close_intent(row))
        observed = self.ready()
        self.assertEqual((observed.state, observed.reason), ("ready", "native-turn-ready"))
        self.assertEqual(self.ready(executor=row["attempt_id"], include_parent=False).state, "ready")
        self.assertEqual(self.ready(executor=row["attempt_id"]).state, "ready")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        path = self.create_delivery(row)
        self.prune_delivery(row, path)
        self.assertEqual(self.ready().state, "ready")

    def test_settled_cancellation_with_unreviewed_terminal_conflict_stays_pending(self):
        row = self.cancelled_row()
        conflicts = {"fixture": {"note": "completed-marker", "failure_class": "pass"}}
        row["terminal_conflicts_b64"] = base64.b64encode(json.dumps(conflicts).encode()).decode()
        self.write_rows(("done", row))
        self.close_result(self.close_intent(row))
        self.assertEqual(self.ready().state, "pending")

    def test_cancellation_with_unreadable_close_journal_stays_pending(self):
        row = self.cancelled_row()
        self.write_rows(("done", row))
        self.close_result(self.close_intent(row))
        with patch.object(parent_close, "cancellation_settled", side_effect=OSError("journal unreadable")):
            self.assertEqual(self.ready().state, "pending")

    def test_settled_cancellation_with_refused_delivery_record_stays_pending(self):
        row = self.cancelled_row()
        row["delivery_persistence_refused"] = "pending-delivery-oversized"
        self.write_rows(("done", row))
        self.close_result(self.close_intent(row))
        self.assertEqual(self.ready().state, "pending")

    def test_cancellation_waits_for_journal_liveness_cleanup_and_delivery(self):
        row = self.cancelled_row()
        self.write_rows(("done", row))
        self.assertEqual(self.ready().state, "pending")
        ledger = self.close_intent(row)
        self.assertEqual(self.ready().state, "pending")
        self.close_result(ledger)
        with patch.object(processes, "_attempt_process_quiescence_impl", return_value=
                          processes.ProcessQuiescence("unverifiable", "fixture-unverifiable")):
            self.assertEqual(self.ready().state, "pending")
        attempt = row["attempt_id"]
        self.scan = processes.ProcessTableScan({attempt: ((424243, "30", "S"),)}, {})
        self.assertEqual(self.ready().state, "pending")
        self.assertEqual(self.ready(executor=attempt, include_parent=False).state, "pending")
        self.scan = processes.ProcessTableScan({}, {})
        self.write_rows(("done", {**row, "cleanup_pending": "1"}))
        self.assertEqual(self.ready().state, "pending")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        self.assertEqual(self.ready().state, "pending")
        self.create_delivery(row)
        self.assertEqual(self.ready().state, "pending")
        self.assertEqual(self.ready(executor=attempt, include_parent=False).state, "pending")


if __name__ == "__main__":
    unittest.main()
