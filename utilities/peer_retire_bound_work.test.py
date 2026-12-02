#!/usr/bin/env python3
"""Retire readiness and refusal output from isolated registry and delivery evidence."""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import argparse
import base64
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import dispatch_contract as dispatch
import dispatch_contract_process as processes
import dispatch_pending_delivery as delivery
import peer_obligations as obligations
import route_parent_close as parent_close
from route_identity import route_hash, route_id_from_hash
from workflow_state import WorkflowLedger


spec = importlib.util.spec_from_file_location("retire_bound_work_fixture",
    Path(__file__).with_name("peer-steward.py"))
steward = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = steward
spec.loader.exec_module(steward)


class RetireBoundWorkTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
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

    def write_rows(self, *entries):
        self.jobs.write_text("".join("\t".join(self.fields(status, row)) + "\n"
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

    def ready(self, *, executor=None, include_parent=True):
        with processes.process_table_scan_scope(fresh=True):
            work, state = obligations.bound_work_for_pane(
                self.identity["pane"], "codex", self.identity["session_id"], jobs=self.jobs,
                execution_attempt_ids=(executor,) if executor else (), include_parent=include_parent)
        self.assertEqual(state, "observed")
        self.assertTrue(work)
        return obligations.pane_readiness(
            server="default", pane=self.identity["pane"], harness="codex",
            session_id=self.identity["session_id"], pid_birth="424242:2", identity_verified=True,
            native_turn="idle", bound_work=work)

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

    def test_retire_refusal_lists_each_blocker_on_stderr(self):
        active, missing, finished = self.row("live"), self.row("missing", route=False), self.row("ready")
        self.scan = processes.ProcessTableScan({active["attempt_id"]: ((424243, "30", "S"),)}, {})
        self.stamp_delivery(missing)
        self.write_rows(("open", active), ("done", missing), ("done", finished))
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
                    _retire_cutover=lambda _: False, _retire_subject_state=lambda _: "present",
                    _native_opencode_turn=lambda *_a, **_kw: None, _record=lambda **_kw: None,
                    _retire_foreground=unittest.mock.Mock(side_effect=AssertionError("exit reached")),
                    _pane_send=unittest.mock.Mock(side_effect=AssertionError("key sent")),
                    _close_pane=unittest.mock.Mock(side_effect=AssertionError("pane closed"))), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = steward.cmd_retire(argparse.Namespace(target="fixture", _resume_request_id=duty["id"]))
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(),
                         "retired=false reason=bound-registered-work-unknown agent=codex name=fixture "
                         "pane=w1:pFixture pending=true request_id=retire-fixture detail="
                         "그 창에 맡긴 일이 아직 열려 있습니다. 그 일이 끝난 뒤 같은 retire를 다시 부르세요\n")
        self.assertEqual(stderr.getvalue(),
                         f"attempt={active['attempt_id']} route={self.route['route_id']} reason=attempt-descendant-live\n"
                         f"attempt={missing['attempt_id']} route=- reason=registered-closure-unknown\n",
                         f"\nretire console:\n{stderr.getvalue()}{stdout.getvalue()}")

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

    def test_failed_attempt_with_pruned_delivery_stays_unknown(self):
        # Revisit this expectation when addressing failed-attempt readiness (case D).
        row = self.row("blocked", note="dead-worker-blocked", failure_class="blocked")
        self.stamp_delivery(row)
        self.write_rows(("done", row))
        self.closed_pass(row)
        self.prune_delivery(row, self.create_delivery(row))
        self.assertEqual(self.ready().state, "unknown")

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
