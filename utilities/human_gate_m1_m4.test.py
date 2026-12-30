#!/usr/bin/env python3
"""Closed behavioral regressions for the approved M1-M4 integration delta."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import types
import unittest


SOURCE = Path(os.environ.get("HEARTING_TEST_SOURCE_ROOT", Path(__file__).resolve().parents[1]))
UTIL = SOURCE / "utilities"
import sys
sys.path.insert(0, str(UTIL))


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, UTIL / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class M1M4(unittest.TestCase):
    def test_m1_cancelled_missing_decision_is_not_release(self):
        route_mod = load("m1_capability_route", "capability-route.py")
        gate = "frame-review"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = root / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            route = {
                "route_id": "route-m1", "route_hash": "hash-m1",
                "launch_compatibility_tuple": {"jobs_path": {"path": str(jobs)}},
                "human_gate_bindings": [{"gate": gate, "release_authority": "any"}],
            }
            journal = jobs.parent / "workflow" / "route-m1" / "journal.jsonl"
            journal.parent.mkdir(parents=True)
            entries = [
                {"workflow_state": "BLOCKED_HUMAN_GATE", "at": "1", "evidence": {"gate": gate}},
                {"workflow_state": "CANCELLED", "at": "2", "evidence": {
                    "gate": gate, "released_gate": gate, "released_by": "user",
                    "actor_kind": "user", "abandon_reason": "operator-decision",
                }},
            ]
            journal.write_text("".join(json.dumps(x) + "\n" for x in entries), encoding="utf-8")
            with self.assertRaises(ValueError):
                route_mod._continuation_gate_release_proof(route, gate)

    def test_m4_watcher_exception_does_not_steal_live_claim(self):
        completion = load("m4_completion", "codex-managed-completion.py")
        receipt_test = load("m4_receipt_test", "human_gate_receipt.test.py")
        import dispatch_pending_delivery as pending
        receipt_mod = receipt_test.load_module()
        with tempfile.TemporaryDirectory() as td:
            fx = receipt_test.Fixture(Path(td), receipt_mod)
            pending.create(
                fx.jobs.parent, recipient_kind="codex-native-queue",
                recipient_key=fx.thread_id, delivery_id=fx.delivery_id,
                session_generation=str(fx.recipient_epoch), session_generation_supported="1",
                attempt_ids=[fx.owner_attempt], parent_attempt_id=fx.owner_attempt,
                route_id=fx.route["route_id"], route_node=fx.route_node,
                receipt=fx.receipt, receipt_digest=fx.record["receipt_digest"],
                row_revisions=fx.record["row_revisions"],
            )
            pending.claim(fx.jobs.parent, fx.thread_id, fx.delivery_id,
                          claim_owner="other", lease_seconds=30,
                          require_generation_proof=True)
            args = types.SimpleNamespace(
                jobs=fx.jobs, parent_session_id=fx.thread_id,
                interval=1, queue_socket=Path(td) / "queue.sock",
                sealed_batch_id=fx.sealed_batch,
            )
            watcher = completion.NoticeWatcher(args, {fx.owner_attempt})
            watcher._one(pending.record_path(fx.jobs.parent, fx.thread_id, fx.delivery_id))
            self.assertEqual(pending.read(fx.jobs.parent, fx.thread_id, fx.delivery_id)["state"], "claimed")


if __name__ == "__main__":
    unittest.main()
