#!/usr/bin/env python3
"""M1–M4 behavioral checks against the same archived or working source.

Time and the enforcement unit's gate policy are controlled;
authority checks remain real.
HEARTING_TEST_SOURCE_ROOT selects a read-only git archive for RED runs.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(os.environ.get("HEARTING_TEST_SOURCE_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "utilities"))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "utilities" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


RF = load("recovery_receipt_fixture", "human_gate_receipt.test.py")
SF = load("recovery_supervisor_fixture", "workflow_supervisor.test.py")
PD = RF.pending


class M1Decision(unittest.TestCase):
    def setUp(self):
        self.fixture = SF.TestGateRelease()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        with contextlib.redirect_stdout(io.StringIO()):
            self.source, self.route_file = self.fixture._blocked()
        self.source["launch_compatibility_tuple"] = {"jobs_path": {"path": str(self.fixture.jobs)}}
        self.gate = "frame-review"
        self.ledger = SF.SUP.ledger_for(self.source, self.fixture.jobs)

    def release(self, decision):
        with contextlib.redirect_stdout(io.StringIO()):
            result = SF.SUP.main(["release", "--route", str(self.route_file), "--gate", self.gate,
                                  "--decision", decision, "--actor", "fixture-user",
                                  "--jobs", str(self.fixture.jobs)])
        self.assertEqual(result, 0)

    def suffix(self, proof):
        return dict(source_route_id=self.source["route_id"], source_route_hash=self.source["route_hash"],
                    human_gate_bindings=self.source["human_gate_bindings"], reused_human_gate_releases=[proof])

    def builder_refuses(self):
        with self.assertRaisesRegex(ValueError, "continuation-human-gate-release-unproven"):
            SF.ROUTE._continuation_gate_release_proof(self.source, self.gate)

    def test_actual_stop_without_decision_is_not_proceed(self):
        self.release("stop")
        last = self.ledger.journal()[-1]
        self.assertEqual(last["workflow_state"], "CANCELLED")
        self.assertNotIn("decision", last["evidence"])
        self.assertEqual(SF.WS.human_gate_resolution(self.ledger.journal(), self.gate)["status"], "stop")
        self.builder_refuses()

    def test_actual_revise_is_not_proceed(self):
        self.release("revise")
        self.builder_refuses()

    def prior_proof(self):
        self.release("proceed")
        proof = SF.ROUTE._continuation_gate_release_proof(self.source, self.gate)
        SF.ROUTE._verify_continuation_gate_release_proofs(self.suffix(proof))
        with self.ledger.lock():
            self.ledger.set_workflow_state("BLOCKED_HUMAN_GATE", evidence={"gate": self.gate})
        return proof

    def test_disabled_gate_policy_accepts_same_work_drift(self):
        proof = self.prior_proof()
        self.assertEqual(SF.ROUTE._verify_continuation_gate_release_proofs(
            self.suffix(proof)), [proof])

    def test_legacy_proceed_without_decision_remains_valid(self):
        with self.ledger.lock():
            self.ledger.set_workflow_state("RUNNING", evidence={"released_gate": self.gate,
                                          "released_by": "fixture-user", "actor_kind": "user"})
        proof = SF.ROUTE._continuation_gate_release_proof(self.source, self.gate)
        self.assertEqual(proof["decision"], "proceed")
        SF.ROUTE._verify_continuation_gate_release_proofs(self.suffix(proof))


class M4LeaseRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = f = RF.Fixture(Path(temp.name), RF.load_module())
        PD.create(f.jobs.parent, recipient_kind="codex-native-queue", recipient_key=f.thread_id,
                  delivery_id=f.delivery_id, session_generation=str(f.recipient_epoch), session_generation_supported="1",
                  attempt_ids=[f.owner_attempt], parent_attempt_id=f.owner_attempt, route_id=f.route["route_id"],
                  route_node=f.route_node, receipt=f.receipt, receipt_digest=f.record["receipt_digest"],
                  row_revisions=f.record["row_revisions"])
        self.path = PD.record_path(f.jobs.parent, f.thread_id, f.delivery_id)
        self.clock = PD.time.monotonic_ns()

    def record(self):
        return json.loads(self.path.read_text())

    def test_expired_claim_has_one_cas_winner(self):
        with mock.patch.object(PD.time, "monotonic_ns", return_value=self.clock):
            PD.claim(self.f.jobs.parent, self.f.thread_id, self.f.delivery_id, claim_owner="old", lease_seconds=1)
        self.clock += 2_000_000_000
        PD.reclaim(self.f.jobs.parent, self.f.thread_id, self.f.delivery_id, now_ns=self.clock)
        winners, failures = [], []
        barrier = threading.Barrier(2)

        def compete(owner):
            barrier.wait(timeout=5)
            try:
                winners.append(PD.claim(self.f.jobs.parent, self.f.thread_id, self.f.delivery_id,
                                        claim_owner=owner, lease_seconds=30))
            except PD.PendingDeliveryError as exc:
                failures.append(str(exc))

        with mock.patch.object(PD.time, "monotonic_ns", return_value=self.clock):
            threads = [threading.Thread(target=compete, args=(owner,)) for owner in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        self.assertEqual((len(winners), len(failures)), (1, 1))
        self.assertEqual(self.record()["attempts"], 2)


if __name__ == "__main__":
    unittest.main()
