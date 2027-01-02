import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import dispatch_terminal_commit as T
import owner_route_binding
import artifact_admission
import artifact_producer

# The one already-loaded handle on capability-route.py; the quick-branch tests
# below compile a real quick route rather than hand-rolling one, so the route
# they verify against is the route the compiler actually emits.
ROUTE = owner_route_binding.ROUTE


import importlib.util
import sys
from split_module_fixture import patch_split, split_patch
from fixtures.host_scan import Descendants, scan_only

_PRODUCER_SPEC = importlib.util.spec_from_file_location(
    "producer_fixture_for_terminal_commit", Path(__file__).with_name("artifact_producer.test.py"))
PRODUCER_FIXTURE = importlib.util.module_from_spec(_PRODUCER_SPEC)
_PRODUCER_SPEC.loader.exec_module(PRODUCER_FIXTURE)



def seal_fixture_route(route, route_file, root, jobs, owner):
    route["artifact_root"] = str(root)
    route["route_hash"] = T.route_identity.route_hash(route)
    route["route_id"] = T.route_identity.route_id_from_hash(route["route_hash"])
    route_file.write_text(json.dumps(route))
    jobs.write_text(f"2026-09-07T00:00:00Z\topen\t{root}\t{root}\towner\t"
        f"attempt_id={owner},worker_type=owner,dispatch_depth=1,registered_worker=1,harness=claude,"
        f"owner_route_id={route['route_id']},owner_route_hash={route['route_hash']},owner_route_file={route_file}\n")


class RecordedNoticeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        scan_only(self, Descendants())
        spec = importlib.util.spec_from_file_location("recorded_notice_fixture", Path(__file__).with_name("dispatch_notice_state.test.py"))
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        self.jobs, self.meta, self.request = fixture.recorded_owner_fixture(Path(self.tmp.name))

    def test_stored_sealed_checkpoint_does_not_imply_publication_or_goal_completion(self):
        with mock.patch.object(T, "owner_completion_state", side_effect=AssertionError("full completion")), \
             mock.patch.object(T, "_completion_request", side_effect=AssertionError("full request")), \
             mock.patch.object(T, "_observe_settled_transaction", side_effect=AssertionError("settlement")), \
             mock.patch.object(T, "_publication_observation", side_effect=AssertionError("publication")):
            result = T.recorded_owner_completion_notice(self.jobs, "done", self.meta)
        self.assertEqual((result["state"], result["checkpoint"]), ("closure-pending", "owner-envelope-sealed"))
        self.assertEqual(result["route_id"], self.meta["owner_route_id"])

    def test_missing_corrupt_foreign_and_symlink_transaction_remain_unknown(self):
        path = T._commit_state_path(self.request)
        original = path.read_text()
        for case in ("missing", "corrupt", "foreign-owner", "wrong-id", "symlink"):
            with self.subTest(case=case):
                path.unlink(missing_ok=True)
                if case == "corrupt":
                    path.write_text("{")
                elif case == "symlink":
                    foreign = path.with_name("foreign.json")
                    foreign.write_text(original)
                    path.symlink_to(foreign)
                elif case in {"foreign-owner", "wrong-id"}:
                    value = json.loads(original)
                    value["owner_attempt_id" if case == "foreign-owner" else "terminal_commit_id"] = "foreign"
                    path.write_text(json.dumps(value))
                result = T.recorded_owner_completion_notice(self.jobs, "done", self.meta)
                self.assertEqual(result["state"], "closure-pending" if case == "missing" else "unknown")
                self.assertNotEqual(result.get("state"), "completed")

    def test_context_reuses_many_refusals_and_invalidates_in_place_updates(self):
        from dispatch_notice_state import NoticeReadContext
        import dispatch_supervision
        import dispatch_session_sweep
        for index in range(12):
            T._record_attempt(self.request, "producer-finalize-failed", f"output-invalid: locator-invalid-component:artifacts/bad{index}|name")
        directory = T._commit_state_path(self.request).parent / "attempts"
        (directory / ("f" * 64 + ".json")).write_text("{")
        record = dispatch_supervision.materialize(self.jobs, {"att-owner"}, reason="workflow-completion-pending")[0]
        context = NoticeReadContext()
        with mock.patch.object(T, "recorded_owner_completion_notice", wraps=T.recorded_owner_completion_notice) as reader, \
             mock.patch.object(T.os, "open", wraps=os.open) as opened:
            self.assertTrue(dispatch_supervision.notice_is_current(record, notice_context=context))
            first_reads = opened.call_count
            def diagnostic_reads():
                return sum(str(call.args[0]).endswith(".json") for call in opened.call_args_list)
            first_diagnostic_reads = diagnostic_reads()
            rendered = dispatch_session_sweep._bounded_receipt_text({**record,
                dispatch_session_sweep.NOTICE_CONTEXT_KEY: context})
            self.assertIn("last recorded closure refusal", rendered)
            self.assertEqual(reader.call_count, 1)
            self.assertEqual(diagnostic_reads(), first_diagnostic_reads)
            # Rendering still opens the exact registry row; that is not cached authority.
            self.assertLessEqual(opened.call_count, first_reads + 1)
            self.assertTrue(dispatch_supervision.notice_is_current(record, notice_context=context))
            self.assertEqual(reader.call_count, 1)
            # Updating an existing refusal leaves the directory membership unchanged.
            T._record_attempt(self.request, "producer-finalize-failed", "output-invalid: locator-invalid-component:artifacts/bad0|name")
            updated = context.owner_completion(self.jobs, "done", self.meta)
            self.assertEqual(updated["last_refusal"]["count"], 2)
            self.assertEqual(reader.call_count, 2)
            path = T._commit_state_path(self.request)
            state = json.loads(path.read_text())
            state["state"] = "route-closed"
            path.write_text(json.dumps(state))
            self.assertEqual(context.owner_completion(self.jobs, "done", self.meta)["checkpoint"], "route-closed")
            self.assertEqual(reader.call_count, 3)
            self.jobs.write_text(self.jobs.read_text().rstrip() + ",generation_note=updated\n")
            context.owner_completion(self.jobs, "done", self.meta)
            self.assertEqual(reader.call_count, 4)
            NoticeReadContext().owner_completion(self.jobs, "done", self.meta)
            self.assertEqual(reader.call_count, 5)
        print(f"recorded notice: 12 valid + 1 corrupt refusals; select/render reader=1; os.open={first_reads}")


class ProducerBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.route_file = self.root / "route.json"
        self.route_file.write_text(json.dumps({"route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64}), encoding="utf-8")
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        cycle_dir = self.root / ".runtime/artifact-producer/v1/cycles"
        cycle_dir.mkdir(parents=True)
        self.cycle_id = "cyc_" + "a" * 32
        (cycle_dir / (self.cycle_id + ".json")).write_bytes(json.dumps({
            "route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64,
            "cycle_id": self.cycle_id, "state": "open", "campaign_id": "camp_" + "b" * 32,
            "producer_id": "prod_" + "c" * 32,
        }, sort_keys=True, separators=(",", ":")).encode())

    def tearDown(self):
        self.tmp.cleanup()

    @mock.patch.object(T.artifact_lifecycle, "read_root_identity", return_value=SimpleNamespace(repository_id="repo_x", artifact_root_id="root_y"))
    @mock.patch.object(owner_route_binding, "resolve_owner_route_lifecycle")
    def test_publish_replay_and_conflict(self, resolve, _identity):
        resolve.return_value = (owner_route_binding.OwnerRouteBinding(str(self.route_file), "rt-abcdef12", "sha256:" + "a" * 64), "current")
        with patch_split(artifact_producer, "cycle_route_admission",
                               return_value=SimpleNamespace(allow=True)):
            first = T.publish_producer_binding(artifact_root=self.root, jobs=self.jobs, route_file=self.route_file,
                                               owner_attempt_id="att-owner", cycle_id=self.cycle_id, owner_begin=True)
            stored = json.loads(first.path.read_text())
            stored["primary"] = str(self.root / "owner-report.md")
            (self.root / "owner-report.md").write_text("primary\n")
            first.path.write_text(json.dumps(stored, sort_keys=True, separators=(",", ":")) + "\n")
            second = T.publish_producer_binding(artifact_root=self.root, jobs=self.jobs, route_file=self.route_file,
                                                owner_attempt_id="att-owner", cycle_id=self.cycle_id, owner_begin=True)
        self.assertNotEqual(first.digest, second.digest)
        self.assertTrue(second.replay)
        self.assertEqual(second.binding["primary"], str(self.root / "owner-report.md"))
        with self.assertRaises(T.TerminalCommitError) as caught:
            T.publish_producer_binding(artifact_root=self.root, jobs=self.jobs, route_file=self.route_file,
                                       owner_attempt_id="att-owner", cycle_id="cyc_" + "d" * 32, owner_begin=True)
        self.assertEqual(caught.exception.code, "producer-binding-mismatch")

    def _record_begun_by(self, route_id, route_hash):
        path = self.root / ".runtime/artifact-producer/v1/cycles" / (self.cycle_id + ".json")
        record = json.loads(path.read_text())
        record.update(route_id=route_id, route_hash=route_hash)
        path.write_bytes(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())

    @mock.patch.object(T.artifact_lifecycle, "read_root_identity", return_value=SimpleNamespace(repository_id="repo_x", artifact_root_id="root_y"))
    @mock.patch.object(owner_route_binding, "resolve_owner_route_lifecycle")
    def test_continuation_owner_binds_the_cycle_its_verified_ancestor_began(self, resolve, _identity):
        resolve.return_value = (owner_route_binding.OwnerRouteBinding(str(self.route_file), "rt-abcdef12", "sha256:" + "a" * 64), "current")
        parent = {"route_id": "rt-parent01", "route_hash": "sha256:" + "p" * 64}
        self._record_begun_by(parent["route_id"], parent["route_hash"])
        own = {"route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64}
        with patch_split(artifact_producer, "cycle_route_admission",
                               return_value=SimpleNamespace(allow=True)) as admission:
            result = T.publish_producer_binding(artifact_root=self.root, jobs=self.jobs, route_file=self.route_file,
                                                owner_attempt_id="att-owner", cycle_id=self.cycle_id, owner_begin=True)
        self.assertEqual(admission.call_args.args[2], own)
        self.assertEqual(admission.call_args.args[1]["route_id"], parent["route_id"])
        self.assertEqual(result.binding["route_id"], "rt-abcdef12")
        self.assertEqual(result.binding["cycle_id"], self.cycle_id)

    @mock.patch.object(T.artifact_lifecycle, "read_root_identity", return_value=SimpleNamespace(repository_id="repo_x", artifact_root_id="root_y"))
    @mock.patch.object(owner_route_binding, "resolve_owner_route_lifecycle")
    def test_a_cycle_begun_outside_the_lineage_or_under_another_hash_stays_refused(self, resolve, _identity):
        resolve.return_value = (owner_route_binding.OwnerRouteBinding(str(self.route_file), "rt-abcdef12", "sha256:" + "a" * 64), "current")
        own = {"route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64}
        parent = {"route_id": "rt-parent01", "route_hash": "sha256:" + "p" * 64}
        cases = (
            ("rt-stranger", "sha256:" + "s" * 64, [own, parent]),
            ("rt-parent01", "sha256:" + "x" * 64, [own, parent]),
            ("rt-parent01", "sha256:" + "p" * 64, T.route_lineage.RouteLineageError("route-lineage-unverified", "x")),
        )
        for begin_id, begin_hash, lineage in cases:
            with self.subTest(begin=begin_id, hash=begin_hash[-4:]):
                self._record_begun_by(begin_id, begin_hash)
                denied = SimpleNamespace(allow=False, reason="cycle-route-binding-mismatch", detail="fixture")
                with patch_split(artifact_producer, "cycle_route_admission", return_value=denied), \
                        self.assertRaises(T.TerminalCommitError) as caught:
                    T.publish_producer_binding(artifact_root=self.root, jobs=self.jobs, route_file=self.route_file,
                                               owner_attempt_id="att-owner", cycle_id=self.cycle_id, owner_begin=True)
                self.assertEqual((caught.exception.code, caught.exception.detail), ("producer-binding-mismatch", "cycle-route"))

    def test_path_is_single_safe_derivation_and_digest_is_bytes(self):
        path = T.producer_binding_path(self.root, "rt-abcdef12", "att-owner")
        self.assertEqual(path, self.root / ".runtime/terminal-commits/v1/rt-abcdef12/att-owner/producer-binding.json")
        with self.assertRaises(T.TerminalCommitError):
            T.producer_binding_path(self.root, "../route", "att-owner")

    def test_a_repeated_refusal_keeps_one_counted_record_instead_of_a_file_per_retry(self):
        # A settlement retried every few seconds against the same refusal once
        # left hundreds of thousands of records in one terminal slot.
        request = T.TerminalCommitRequest(self.route_file, "att-owner", self.jobs, self.root)
        for _ in range(3):
            T._record_attempt(request, "producer-finalize-failed", "parent-cycle-not-sealed: " + self.cycle_id)
        T._record_attempt(request, "recovery-unavailable", "material-primary-required")
        attempts = T.terminal_slot(self.root, "rt-abcdef12", "att-owner") / "attempts"
        records = sorted((json.loads(path.read_text(encoding="utf-8")) for path in attempts.iterdir()),
                         key=lambda record: record["reason"])
        self.assertEqual([(record["reason"], record["count"]) for record in records],
                         [("producer-finalize-failed", 3), ("recovery-unavailable", 1)])
        self.assertLessEqual(records[0]["first_ns"], records[0]["last_ns"])
        self.assertEqual(records[1]["first_ns"], records[1]["last_ns"])

    def test_latest_refusal_is_request_bound_and_skips_corrupt_records(self):
        request = T.TerminalCommitRequest(self.route_file, "att-owner", self.jobs, self.root)
        T._record_attempt(request, "output-invalid", "locator-invalid-component:artifacts/bad|name.txt")
        T._record_attempt(request, "recovery-unavailable", "material-primary-required")
        attempts = T._commit_state_path(request).parent / "attempts"
        rows = {json.loads(path.read_text())["reason"]: path for path in attempts.glob("*.json")}
        output = json.loads(rows["output-invalid"].read_text())
        recovery = json.loads(rows["recovery-unavailable"].read_text())
        output["first_ns"], output["last_ns"] = 50, 100
        recovery["first_ns"], recovery["last_ns"] = 150, 200
        rows["output-invalid"].write_text(json.dumps(output))
        rows["recovery-unavailable"].write_text(json.dumps(recovery))
        latest = T.last_owner_refusal(request)
        self.assertEqual((latest["reason"], latest["last_ns"]), ("recovery-unavailable", 200))
        self.assertIsNone(latest["remediation"])

        rows["recovery-unavailable"].write_text("not-json")
        foreign = T.TerminalCommitRequest(self.route_file, "att-foreign", self.jobs, self.root)
        T._record_attempt(foreign, "transaction-conflict", "foreign-owner")
        fallback = T.last_owner_refusal(request)
        self.assertEqual(fallback["reason"], "output-invalid")
        self.assertEqual(fallback["detail"], "locator-invalid-component:artifacts/bad|name.txt")
        self.assertEqual(fallback["record_path"], str(rows["output-invalid"]))
        self.assertIn("Correct the reported locator", fallback["remediation"])

    def test_owner_prerequisites_keep_resource_evidence_and_do_not_invent_a_second_owner(self):
        # SD-154 A-2: `_marker_identity_row`'s own evidence-sha recompute is now
        # `evidence_currency`'s result (single recompute site, A-SD154-8), which
        # proves full schema-v2 identity (schema_version/sequence/history-byte
        # match) the way every real `write_completion_marker` marker already
        # does -- so the fixture marker needs those fields too, and a stale
        # digest now reads `completion-evidence-revised-unrecorded` (owner can
        # recover with `revise`), not the retired `completion-evidence-hash-mismatch`.
        evidence=self.root/"resource.json"; evidence.write_text('{"exit_code":0}')
        resource={"id":"run","kind":"resource-runner","completion_gate":"lab-run"}
        publish={"id":"publish","kind":"capability-owner","unit":"_kernel/owner",
                 "dispatch_depth":1,"depends_on":["run"]}
        terminal={**publish,"id":"sync","terminal":True,"depends_on":["publish"]}
        route={"route_id":"rt-resource-owner","route_hash":"sha256:fixture","nodes":[resource,publish,terminal]}
        directory=ROUTE.completion_dir(route["route_id"],jobs=self.jobs); directory.mkdir(parents=True)
        marker={"schema_version":2,"route_id":route["route_id"],"route_hash":route["route_hash"],
                "node_id":"run","completion_gate":"lab-run","registered_worker":False,"sequence":1,
                "evidence":{"path":str(evidence),"sha256":ROUTE.evidence_digest(evidence)}}
        (directory/"run.json").write_text(json.dumps(marker))
        (directory/"run.1.json").write_text(json.dumps(marker))
        self.assertEqual(ROUTE.owner_terminal_prerequisites(route,terminal,self.jobs),{})
        self.assertEqual(self.jobs.read_text(),"")

    def test_route_children_consumes_exact_owner_and_inline_gate_proofs(self):
        route = {"route_id": "rt-gate-proof", "route_hash": "sha256:" + "a" * 64,
                 "nodes": [{"id": "execute", "terminal": True}],
                 "workflow_contract": {"terminal_nodes": ["execute"]}}
        inline_jobs = self.root / "inline-jobs.log"
        inline_jobs.write_text("", encoding="utf-8")
        request = T.TerminalCommitRequest(self.route_file, "att-owner", inline_jobs, self.root)
        inline_gate = {"execute": {"passed": True, "current": True,
                                    "attempt_id": "att-inline", "attempt_readiness": "ready"}}
        self.assertEqual(T._prove_route_children(request, route, inline_gate).status, "proved")
        owner_gate = {"execute": {"passed": True, "source": "owner-terminal",
                                   "attempt_id": "att-owner", "current": True,
                                   "attempt_readiness": "quiescent"}}
        self.assertEqual(T._prove_route_children(request, route, owner_gate).status, "proved")

    def test_terminal_reasons_are_the_prd_closed_set(self):
        self.assertEqual(T.TERMINAL_REASONS, {
            "route-identity-unverified", "terminal-marker-not-current", "child-not-quiescent",
            "producer-binding-required", "producer-binding-mismatch", "route-close-failed",
            "producer-finalize-failed", "transaction-conflict", "recovery-unavailable",
        })

    def test_detail_rejection_axes_map_to_canonical_reason_without_mutation(self):
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))
        expected = {
            "owner-route-mismatch": "route-identity-unverified",
            "terminal-attempt-not-pass": "terminal-marker-not-current",
            "child-not-terminal": "child-not-quiescent",
            "active-retry": "child-not-quiescent",
            "active-review-lease": "producer-finalize-failed",
        }
        for detail, reason in expected.items():
            proof = T._proof_failure(detail)
            self.assertEqual(proof.reason, reason)
            self.assertEqual(proof.detail, detail)
        self.assertEqual(before, sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")))

    def test_non_producer_absent_binding_is_not_applicable(self):
        route = {"route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64,
                 "capability": "fixture-cap", "capability_mode": "default", "nodes": []}
        seal_fixture_route(route, self.route_file, self.root, self.jobs, "att-owner")
        owner = owner_route_binding.OwnerRouteBinding(str(self.route_file), route["route_id"], route["route_hash"])
        with mock.patch.object(T, "validate_owner_route", return_value=owner), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = {"route": {"passed": True}}
            proof = T.prove_terminal_authority(T.TerminalCommitRequest(
                self.route_file, "att-owner", self.jobs, self.root))
        self.assertEqual((proof.status, proof.reason, proof.detail),
                         ("proved", None, "producer-binding:not-applicable"))

    def test_producer_missing_binding_remains_required(self):
        route = {"route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64,
                 "capability": "autopilot-code", "capability_mode": "dev", "nodes": []}
        seal_fixture_route(route, self.route_file, self.root, self.jobs, "att-owner")
        owner = owner_route_binding.OwnerRouteBinding(str(self.route_file), route["route_id"], route["route_hash"])
        with mock.patch.object(T, "validate_owner_route", return_value=owner), \
             patch_split(T, "_route_module") as route_module, \
             mock.patch.object(T, "load_producer_binding",
                               side_effect=T.TerminalCommitError("producer-binding-required")):
            route_module.return_value.terminal_gate_observation.return_value = {"route": {"passed": True}}
            proof = T.prove_terminal_authority(T.TerminalCommitRequest(
                self.route_file, "att-owner", self.jobs, self.root))
        self.assertEqual((proof.status, proof.reason), ("rejected", "producer-binding-required"))

    def test_producer_present_binding_proves_and_foreign_binding_is_rejected_without_mutation(self):
        route = {"route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64,
                 "capability": "autopilot-code", "capability_mode": "dev", "nodes": []}
        seal_fixture_route(route, self.route_file, self.root, self.jobs, "att-owner")
        owner = owner_route_binding.OwnerRouteBinding(str(self.route_file), route["route_id"], route["route_hash"])
        cycle_id = "cyc_" + "d" * 32
        cycle_path = self.root / ".runtime/artifact-producer/v1/cycles" / f"{cycle_id}.json"
        cycle_path.parent.mkdir(parents=True, exist_ok=True)
        cycle_path.write_text(json.dumps({"state": "open"}), encoding="utf-8")
        binding = SimpleNamespace(binding={"route_hash": route["route_hash"], "cycle_id": cycle_id,
            "cycle_record_digest": T.cycle_identity_digest({"state":"open"})})
        with mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=True), \
             patch_split(T, "_route_module") as route_module, \
             mock.patch.object(T, "load_producer_binding", return_value=binding), \
             patch_split(artifact_producer, "cycle_route_admission", return_value=SimpleNamespace(allow=True)), \
             split_patch("artifact_producer._live_review_lease", return_value=None):
            route_module.return_value.terminal_gate_observation.return_value = {"route": {"passed": True}}
            proof = T.prove_terminal_authority(T.TerminalCommitRequest(
                self.route_file, "att-owner", self.jobs, self.root))
        self.assertEqual((proof.status, proof.reason), ("proved", None))
        before = sorted((str(path.relative_to(self.root)), path.read_bytes())
                        for path in self.root.rglob("*") if path.is_file())
        foreign = SimpleNamespace(binding={"route_hash": "sha256:" + "f" * 64, "cycle_id": cycle_id})
        with mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=True), \
             patch_split(T, "_route_module") as route_module, \
             mock.patch.object(T, "load_producer_binding", return_value=foreign):
            route_module.return_value.terminal_gate_observation.return_value = {"route": {"passed": True}}
            rejected = T.prove_terminal_authority(T.TerminalCommitRequest(
                self.route_file, "att-owner", self.jobs, self.root))
        self.assertEqual((rejected.status, rejected.reason), ("rejected", "producer-binding-mismatch"))
        after = sorted((str(path.relative_to(self.root)), path.read_bytes())
                       for path in self.root.rglob("*") if path.is_file())
        self.assertEqual(before, after)


    def test_closed_or_moved_cycle_still_proves_the_binding(self):
        # §45 D-123: the cycle's state and campaign are not part of its identity.
        route = {"route_id": "rt-abcdef12", "route_hash": "sha256:" + "a" * 64,
                 "capability": "autopilot-code", "capability_mode": "dev", "nodes": []}
        seal_fixture_route(route, self.route_file, self.root, self.jobs, "att-owner")
        owner = owner_route_binding.OwnerRouteBinding(str(self.route_file), route["route_id"], route["route_hash"])
        cycle_id = "cyc_" + "d" * 32
        bound = {"state": "open", "campaign_id": "camp_" + "1" * 32, "cycle_id": cycle_id,
                 "producer_id": "prod_" + "2" * 32, "route_id": route["route_id"],
                 "route_hash": route["route_hash"], "route_file": str(self.route_file)}
        cycle_path = self.root / ".runtime/artifact-producer/v1/cycles" / f"{cycle_id}.json"
        cycle_path.parent.mkdir(parents=True, exist_ok=True)
        binding = SimpleNamespace(binding={
            "route_hash": route["route_hash"], "cycle_id": cycle_id, "campaign_id": bound["campaign_id"],
            "cycle_record_digest": T.cycle_identity_digest(bound)})

        def prove(record):
            cycle_path.write_text(json.dumps(record), encoding="utf-8")
            with mock.patch.object(T, "validate_owner_route", return_value=owner), \
                 mock.patch.object(T, "producer_lifecycle_applies", return_value=True), \
                 patch_split(T, "_route_module") as route_module, \
                 mock.patch.object(T, "load_producer_binding", return_value=binding), \
                 patch_split(artifact_producer, "cycle_route_admission", return_value=SimpleNamespace(allow=True)), \
                 split_patch("artifact_producer._live_review_lease", return_value=None):
                route_module.return_value.terminal_gate_observation.return_value = {"route": {"passed": True}}
                return T.prove_terminal_authority(T.TerminalCommitRequest(
                    self.route_file, "att-owner", self.jobs, self.root))

        closed_and_moved = {**bound, "state": "sealed", "campaign_id": "camp_" + "9" * 32}
        self.assertEqual(prove(closed_and_moved).status, "proved")
        drifted = prove({**closed_and_moved, "producer_id": "prod_" + "8" * 32})
        self.assertEqual((drifted.status, drifted.reason, drifted.detail),
                         ("rejected", "producer-binding-mismatch", "cycle-identity-drift"))


class ContinuationTerminalSettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.route_file = self.root / "route.json"
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.route = {"route_id": "rt-a3fixture", "route_hash": "sha256:" + "a" * 64,
            "nodes": [{"id": "execute", "terminal": True}],
            "workflow_contract": {"terminal_nodes": ["execute"]},
            "capability": "fixture-cap", "capability_mode": "default"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_terminal_proof_uses_shared_lineage_admission_before_any_settlement_mutation(self):
        route = dict(self.route, capability="autopilot-code", effective_intensity="standard")
        seal_fixture_route(route, self.route_file, self.root, self.jobs, "att-a3fixture")
        owner = owner_route_binding.OwnerRouteBinding(
            str(self.route_file), route["route_id"], route["route_hash"])
        cycle_id = "cyc_" + "d" * 32
        cycle = {"cycle_id": cycle_id, "campaign_id": "camp_" + "b" * 32,
            "producer_id": "prod_" + "c" * 32, "route_id": route["route_id"],
            "route_hash": route["route_hash"], "route_file": str(self.route_file),
            "capability": route["capability"], "intensity": route["effective_intensity"], "state": "open"}
        cycle_path = self.root / ".runtime/artifact-producer/v1/cycles" / f"{cycle_id}.json"
        cycle_path.parent.mkdir(parents=True, exist_ok=True)
        cycle_path.write_text(json.dumps(cycle), encoding="utf-8")
        binding = SimpleNamespace(binding={"route_hash": route["route_hash"], "cycle_id": cycle_id,
            "cycle_record_digest": T.cycle_identity_digest(cycle)})
        before = sorted((str(path.relative_to(self.root)), path.read_bytes())
                        for path in self.root.rglob("*") if path.is_file())
        denied = SimpleNamespace(allow=False, reason="cycle-route-binding-mismatch:lineage-fork", detail="fork")
        with mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=True), \
             mock.patch.object(T, "load_producer_binding", return_value=binding), \
             patch_split(T, "_route_module") as route_module, \
             patch_split(artifact_producer, "cycle_route_admission", return_value=denied):
            route_module.return_value.terminal_gate_observation.return_value = {"execute": {"passed": True}}
            proof = T.prove_terminal_authority(T.TerminalCommitRequest(
                self.route_file, "att-a3fixture", self.jobs, self.root))
        self.assertEqual((proof.status, proof.reason), ("rejected", "producer-binding-mismatch"))
        after = sorted((str(path.relative_to(self.root)), path.read_bytes())
                       for path in self.root.rglob("*") if path.is_file())
        self.assertEqual(before, after)


class RelatedOwnerDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.route_file = self.root / "route.json"
        self.jobs = self.root / "jobs.log"
        self.route = {
            "route_id": "rt-related-owner",
            "route_hash": "sha256:" + "c" * 64,
            "nodes": [{"id": "owner-terminal", "kind": "capability-owner",
                        "unit": "_kernel/owner", "dispatch_depth": 1, "terminal": True}],
            "workflow_contract": {"terminal_nodes": ["owner-terminal"]},
        }
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")
        self.jobs.write_text("", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def row(self, status, attempt, *, owner_route_id=None, owner_route_hash=None,
            note="dead-launch-error", failure_class="runtime-error",
            launch_outcome="reaped-before-publish", **values):
        fields = {
            "attempt_schema_version": "2", "dispatch_depth": "1",
            "transport": "headless", "execution_surface": "registered-headless",
            "registered_worker": "1", "fallback_hop": "same-harness-headless",
            "worker_type": "owner", "unit": "_kernel/owner", "attempt_id": attempt,
            "note": note, "failure_class": failure_class,
            "launch_outcome": launch_outcome,
        }
        if owner_route_id is not None:
            fields["owner_route_id"] = owner_route_id
        if owner_route_hash is not None:
            fields["owner_route_hash"] = owner_route_hash
        fields.update(values)
        return "2026-09-21T00:00:00Z\t{}\t{}\t{}\towner\t{}".format(
            status, self.root, self.root,
            ",".join(f"{key}={value}" for key, value in fields.items()))

    def request(self):
        return T.TerminalCommitRequest(self.route_file, "att-latest", self.jobs, self.root)

    def owner_gate(self, **values):
        return {"owner-terminal": {"passed": True, "current": True,
                                    "source": "owner-terminal", "attempt_id": "att-latest",
                                    "attempt_readiness": "quiescent", **values}}

    def test_child_proof_batches_process_observations(self):
        import dispatch_contract_process as process_module

        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched", launch_claimed="0")
        processes = [subprocess.Popen(["sleep", "30"], start_new_session=True)
                     for _ in range(3)]
        try:
            children = []
            for index, process in enumerate(processes):
                identity = T.dispatch_contract.process_launch_identity(process.pid)
                children.append(self.row(
                    "done", f"att-child-{index}",
                    owner_route_id=self.route["route_id"],
                    owner_route_hash=self.route["route_hash"],
                    launch_outcome="running", launch_claimed="1", **identity))
            self.jobs.write_text("\n".join([latest, *children]) + "\n", encoding="utf-8")
            with mock.patch.object(process_module, "scan_process_table",
                                   wraps=process_module.scan_process_table) as scan:
                proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
            self.assertEqual((proof.status, proof.reason), ("rejected", "child-not-quiescent"))
            self.assertEqual(scan.call_count, 1, "R5_SCAN_ONCE")
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                process.wait(timeout=5)

    def test_child_proof_process_table_walks_do_not_grow_with_children(self):
        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched", launch_claimed="0")
        original_scandir = os.scandir
        original_listdir = os.listdir
        counts = {}
        verdicts = {}

        for child_count in (3, 6):
            processes = [subprocess.Popen(["sleep", "30"], start_new_session=True)
                         for _ in range(child_count)]
            try:
                children = []
                for index, process in enumerate(processes):
                    identity = T.dispatch_contract.process_launch_identity(process.pid)
                    children.append(self.row(
                        "done", f"att-quiet-child-{child_count}-{index}",
                        owner_route_id=self.route["route_id"],
                        owner_route_hash=self.route["route_hash"],
                        launch_outcome="running", launch_claimed="1", **identity))
                for process in processes:
                    process.terminate()
                for process in processes:
                    process.wait(timeout=5)
                self.jobs.write_text("\n".join([latest, *children]) + "\n",
                                     encoding="utf-8")
                counts[child_count] = 0

                def count_proc_scandir(path="."):
                    if Path(path) == Path("/proc"):
                        counts[child_count] += 1
                    return original_scandir(path)

                def count_proc_listdir(path="."):
                    if Path(path) == Path("/proc"):
                        counts[child_count] += 1
                    return original_listdir(path)

                with mock.patch.object(os, "scandir", count_proc_scandir), \
                     mock.patch.object(os, "listdir", count_proc_listdir):
                    proof = T._prove_route_children(
                        self.request(), self.route, self.owner_gate())
                verdicts[child_count] = proof.status
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                for process in processes:
                    if process.poll() is None:
                        process.wait(timeout=5)

        self.assertEqual(verdicts, {3: "proved", 6: "proved"})
        self.assertGreater(counts[3], 0, "quiet child proof must observe /proc")
        print(f"R5 quiet child proof /proc enumerations: N=3:{counts[3]} N=6:{counts[6]}")
        self.assertEqual(counts[3], counts[6], "R5_QUIET_PROC_ENUMERATIONS_SCALE_WITH_CHILDREN")

    def test_child_proof_without_process_probes_does_not_scan(self):
        import dispatch_contract_process as process_module

        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched", launch_claimed="0")
        cases = (
            (latest + "\n", self.owner_gate()),
            (latest + "\n" + self.row(
                "done", "att-unlaunched", launch_claimed="0",
                note="completed-marker", failure_class="pass",
                launch_outcome="never-launched") + "\n", self.owner_gate()),
            (self.row("done", "att-child", owner_route_id=self.route["route_id"],
                      owner_route_hash=self.route["route_hash"]) + "\n",
             {"owner-terminal": {"passed": False}}),
        )
        for rows, gates in cases:
            with self.subTest(rows=rows[-70:]):
                self.jobs.write_text(rows, encoding="utf-8")
                with mock.patch.object(process_module, "scan_process_table",
                                       wraps=process_module.scan_process_table) as scan, \
                     mock.patch.object(T.dispatch_contract, "attempt_process_quiescence",
                                       wraps=T.dispatch_contract.attempt_process_quiescence) as probe:
                    T._prove_route_children(self.request(), self.route, gates)
                self.assertEqual(probe.call_count, 0, "R5_NO_PROBE_NO_SCAN")
                self.assertEqual(scan.call_count, 0, "R5_NO_PROBE_NO_SCAN")

    def test_repeated_child_proofs_take_fresh_process_scans(self):
        import dispatch_contract_process as process_module

        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched", launch_claimed="0")
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            identity = T.dispatch_contract.process_launch_identity(process.pid)
            child = self.row("done", "att-child", owner_route_id=self.route["route_id"],
                             owner_route_hash=self.route["route_hash"],
                             launch_outcome="running", launch_claimed="1", **identity)
            self.jobs.write_text(latest + "\n" + child + "\n", encoding="utf-8")
            with mock.patch.object(process_module, "scan_process_table",
                                   wraps=process_module.scan_process_table) as scan:
                T._prove_route_children(self.request(), self.route, self.owner_gate())
                T._prove_route_children(self.request(), self.route, self.owner_gate())
            self.assertEqual(scan.call_count, 2,
                             "each proof starts with a fresh process observation")
        finally:
            process.terminate()
            process.wait(timeout=5)

    def test_locked_child_proof_takes_a_fresh_process_scan(self):
        import dispatch_contract_process as process_module

        owner_row = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                             owner_route_hash=self.route["route_hash"],
                             note="completed-marker", failure_class="pass",
                             launch_outcome="never-launched", launch_claimed="0")
        self.jobs.write_text(owner_row + "\n", encoding="utf-8")
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        identity = T.dispatch_contract.process_launch_identity(process.pid)
        live_child = self.row(
            "done", "att-live-at-lock", owner_route_id=self.route["route_id"],
            owner_route_hash=self.route["route_hash"], dispatch_depth="2",
            worker_type="stage", parent_attempt_id="att-latest",
            launch_outcome="running", launch_claimed="1", **identity)
        original_lock = T._jobs_lock
        lock_entered = []
        closed = []

        @contextlib.contextmanager
        def lock_boundary(jobs):
            with original_lock(jobs) as lock:
                lock_entered.append(True)
                with Path(jobs).open("a", encoding="utf-8") as stream:
                    stream.write(live_child + "\n")
                yield lock

        def exact_gate():
            gate = self.owner_gate()["owner-terminal"]
            gate.update({"node_id": "owner-terminal", "completion_gate": "owner-terminal/v1",
                         "marker_digest": "sha256:" + "1" * 64,
                         "evidence_digest": "sha256:" + "2" * 64})
            return {"owner-terminal": gate}

        owner = owner_route_binding.OwnerRouteBinding(
            str(self.route_file), self.route["route_id"], self.route["route_hash"])
        services = T.TerminalCommitServices(
            close_route=lambda *args, **kwargs: closed.append("close"),
            finalize_exact_cycle=lambda *args, **kwargs: closed.append("finalize"),
            seal_envelope=lambda **kwargs: closed.append("envelope"))
        try:
            with mock.patch.object(T, "verify_request_identity"), \
                 patch_split(T, "validate_owner_route", return_value=owner), \
                 patch_split(T, "producer_lifecycle_applies", return_value=False), \
                 patch_split(T, "_jobs_lock", side_effect=lock_boundary), \
                 patch_split(T, "_route_module") as route_module, \
                 mock.patch.object(process_module, "scan_process_table",
                                   wraps=process_module.scan_process_table) as scan:
                route_module.return_value.terminal_gate_observation.side_effect = (
                    lambda *_args, **_kwargs: exact_gate())
                self.assertEqual(T.prove_terminal_authority(self.request()).status, "proved")
                result = T.settle_terminal_commit(self.request(), services)
            self.assertEqual(lock_entered, [True])
            self.assertEqual((result.result, result.reason),
                             ("recoverable", "child-not-quiescent"))
            self.assertEqual(scan.call_count, 1,
                             "quiet outer proof skips scan; lock reproof observes the new live child")
            self.assertEqual(closed, [])
        finally:
            process.terminate()
            process.wait(timeout=5)

    def test_earlier_owner_with_live_process_blocks_latest_quiescent_owner(self):
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            identity = T.dispatch_contract.process_launch_identity(process.pid)
            live = {"pid": identity["pid"], "pid_start": identity["pid_start"],
                    "pgid": identity["pgid"], **identity}
            earlier = self.row("done", "att-earlier", owner_route_id=self.route["route_id"],
                               owner_route_hash=self.route["route_hash"], **live,
                               launch_outcome="running")
            latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                              owner_route_hash=self.route["route_hash"],
                              note="completed-marker", failure_class="pass",
                              launch_outcome="never-launched")
            self.jobs.write_text(earlier + "\n" + latest + "\n", encoding="utf-8")
            proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
            self.assertEqual((proof.status, proof.reason), ("rejected", "child-not-quiescent"))
            calls = []
            owner = owner_route_binding.OwnerRouteBinding(
                str(self.route_file), self.route["route_id"], self.route["route_hash"])
            services = T.TerminalCommitServices(
                close_route=lambda *args, **kwargs: calls.append("close"),
                finalize_exact_cycle=lambda *args, **kwargs: calls.append("finalize"),
                seal_envelope=lambda **kwargs: calls.append("envelope"),
            )
            with mock.patch.object(T, "verify_request_identity"), \
                 mock.patch.object(T, "validate_owner_route", return_value=owner), \
                 mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
                 patch_split(T, "_route_module") as route_module:
                route_module.return_value.terminal_gate_observation.return_value = self.owner_gate()
                transaction = T.settle_terminal_commit(self.request(), services)
            self.assertEqual((transaction.result, transaction.reason),
                             ("recoverable", "child-not-quiescent"))
            self.assertTrue(transaction.next_step["retry_when"])
            self.assertEqual(calls, [])
        finally:
            process.terminate()
            process.wait(timeout=5)

    def test_owner_conflict_is_not_hidden_by_owner_alias_binding(self):
        conflict = self.row("done", "att-conflict", owner_route_id=self.route["route_id"],
                            owner_route_hash=self.route["route_hash"],
                            terminal_conflict="1", conflicting_terminal_note="completed-marker",
                            conflicting_failure_class="runtime-error")
        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched")
        self.jobs.write_text(conflict + "\n" + latest + "\n", encoding="utf-8")
        proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
        self.assertEqual((proof.status, proof.reason, proof.detail),
                         ("rejected", "transaction-conflict", "child-terminal-conflict"))

    def test_latest_owner_is_quiescent_and_unrelated_owner_is_non_blocking(self):
        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched")
        unrelated = self.row("done", "att-unrelated", owner_route_id="rt-unrelated",
                             owner_route_hash="sha256:" + "d" * 64,
                             note="dead-launch-error", failure_class="runtime-error")
        self.jobs.write_text(latest + "\n" + unrelated + "\n", encoding="utf-8")
        proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
        self.assertEqual((proof.status, proof.reason), ("proved", None))

    def test_terminal_proof_keeps_damaged_or_uncommitted_registry_unknown(self):
        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched")
        child = self.row("open", "att-hidden", dispatch_depth="2",
                         worker_type="stage", parent_attempt_id="att-latest")
        for suffix in (b"\xff\n", child.encode("utf-8")):
            with self.subTest(suffix=suffix[:20]):
                self.jobs.write_bytes((latest + "\n").encode("utf-8") + suffix)
                before = self.jobs.read_bytes()
                proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
                self.assertEqual((proof.status, proof.reason),
                                 ("rejected", "route-identity-unverified"))
                self.assertEqual(self.jobs.read_bytes(), before)

        # Committing the newline reveals the real open child; it still cannot
        # be hidden by the cache's earlier prefix or by an exact owner gate.
        self.jobs.write_text(latest + "\n" + child + "\n", encoding="utf-8")
        self.assertEqual(T._prove_route_children(
            self.request(), self.route, self.owner_gate()).status, "rejected")

        # Valid malformed history and a literal replacement character keep
        # the prior tolerant semantics once the current text is complete.
        self.jobs.write_text(latest + "\nmalformed \ufffd\n", encoding="utf-8")
        self.assertEqual(T._prove_route_children(
            self.request(), self.route, self.owner_gate()).status, "proved")

    def test_a_registered_row_closed_without_ever_launching_does_not_block_settlement(self):
        # OpenCode r4 leg1: a `test` row was registered, never claimed, then closed by a marker;
        # it has no process identity because nothing was ever spawned.
        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass", launch_outcome="never-launched")
        stage = {"worker_type": "stage", "dispatch_depth": "2", "parent_attempt_id": "att-latest",
                 "launch_claimed": "0", "note": "completed-marker", "failure_class": "pass", "launch_outcome": ""}
        unlaunched = self.row("done", "att-unlaunched", **stage)
        self.jobs.write_text(latest + "\n" + unlaunched + "\n", encoding="utf-8")
        proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
        self.assertEqual((proof.status, proof.reason), ("proved", None))
        # A row that did claim its launch but has lost its process identity still blocks.
        claimed = self.row("done", "att-unlaunched", **{**stage, "launch_claimed": "1"})
        T.dispatch_contract._atomic_registry_replace(self.jobs, [latest.rstrip("\n"), claimed.rstrip("\n")])
        proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
        self.assertEqual((proof.status, proof.reason), ("rejected", "child-not-quiescent"))
        # Any process identity keeps the ordinary quiescence check, whatever the launch flags say.
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            identity = T.dispatch_contract.process_launch_identity(process.pid)
            live = self.row("done", "att-unlaunched", **{**stage, **identity, "launch_outcome": "running"})
            T.dispatch_contract._atomic_registry_replace(self.jobs, [latest.rstrip("\n"), live.rstrip("\n")])
            proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
            self.assertEqual((proof.status, proof.reason), ("rejected", "child-not-quiescent"))
        finally:
            process.terminate()
            process.wait(timeout=5)

    def test_a_poll_fallback_parent_gets_no_completion_notice_attempt(self):
        self.assertFalse(T._parent_has_notice_carrier(
            {"parent_sid": "ses", "parent_completion_delivery": "poll-fallback"}))
        self.assertFalse(T._parent_has_notice_carrier({"parent_completion_delivery": "opencode-turn"}))
        self.assertTrue(T._parent_has_notice_carrier(
            {"parent_sid": "ses", "parent_completion_delivery": "opencode-turn"}))
        self.assertTrue(T._parent_has_notice_carrier({"parent_attempt_id": "att-owner"}))

    def test_reaped_failed_owner_allows_valid_inline_fallback(self):
        failed = self.row("done", "att-reaped", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"])
        self.jobs.write_text(failed + "\n", encoding="utf-8")
        inline_gate = {"owner-terminal": {"passed": True, "current": True,
                                           "attempt_id": "att-inline", "attempt_readiness": "ready"}}
        proof = T._prove_route_children(self.request(), self.route, inline_gate)
        self.assertEqual((proof.status, proof.reason), ("proved", None))

    def test_mismatched_owner_aliases_fail_closed(self):
        for values in (
            {"owner_route_id": self.route["route_id"], "owner_route_hash": "sha256:" + "e" * 64},
            {"owner_route_id": "rt-other", "owner_route_hash": self.route["route_hash"]},
        ):
            with self.subTest(values=values):
                self.jobs.write_text(self.row("done", "att-bad", **values) + "\n", encoding="utf-8")
                proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
                self.assertEqual((proof.status, proof.reason),
                                 ("rejected", "route-identity-unverified"))

    def test_unrelated_incomplete_owner_tuple_does_not_block_current_owner(self):
        latest = self.row("done", "att-latest", owner_route_id=self.route["route_id"],
                          owner_route_hash=self.route["route_hash"],
                          note="completed-marker", failure_class="pass",
                          launch_outcome="never-launched")
        unrelated = self.row("done", "att-unrelated",
                             owner_route_id="rt-unrelated",
                             note="dead-launch-error", failure_class="runtime-error")
        self.jobs.write_text(latest + "\n" + unrelated + "\n", encoding="utf-8")
        proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
        self.assertEqual((proof.status, proof.reason), ("proved", None))

    def test_related_incomplete_owner_tuple_still_fails_closed(self):
        malformed = self.row("done", "att-malformed",
                             owner_route_id=self.route["route_id"])
        self.jobs.write_text(malformed + "\n", encoding="utf-8")
        proof = T._prove_route_children(self.request(), self.route, self.owner_gate())
        self.assertEqual((proof.status, proof.reason),
                         ("rejected", "route-identity-unverified"))

    def _report_terminal_route(self):
        route = dict(self.route)
        route["nodes"] = [{"id": "report", "kind": "pipeline-stage",
                           "unit": "editorial/report", "dispatch_depth": 2,
                           "terminal": True}]
        route["workflow_contract"] = {"terminal_nodes": ["report"]}
        self.route_file.write_text(json.dumps(route), encoding="utf-8")
        return route

    def _depth2_report_row(self, status, attempt, **values):
        return self.row(
            status, attempt,
            owner_route_id="rt-inherited-owner",
            owner_route_hash="sha256:" + "9" * 64,
            dispatch_depth="2", worker_type="stage", unit="editorial/report",
            route_id=self.route["route_id"], route_hash=self.route["route_hash"],
            route_node="report", parent_attempt_id="att-old-parent", **values,
        )

    def test_depth2_uses_own_route_tuple_despite_inherited_owner_context(self):
        route = self._report_terminal_route()
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            identity = T.dispatch_contract.process_launch_identity(process.pid)
            live = {"pid": identity["pid"], "pid_start": identity["pid_start"],
                    "pgid": identity["pgid"], **identity}
            row = self._depth2_report_row(
                "done", "att-report-live", launch_outcome="running", **live)
            self.jobs.write_text(row + "\n", encoding="utf-8")
            request = T.TerminalCommitRequest(
                self.route_file, "att-current-owner", self.jobs, self.root)
            gates = {"report": {"passed": True, "current": True,
                                "attempt_id": "att-report-live",
                                "attempt_readiness": "quiescent"}}
            proof = T._prove_route_children(request, route, gates)
            self.assertEqual((proof.status, proof.reason),
                             ("rejected", "child-not-quiescent"))
        finally:
            process.terminate()
            process.wait(timeout=5)

    def test_reaped_depth2_with_inherited_owner_context_keeps_existing_policy(self):
        route = self._report_terminal_route()
        row = self._depth2_report_row("done", "att-report-reaped")
        self.jobs.write_text(row + "\n", encoding="utf-8")
        request = T.TerminalCommitRequest(
            self.route_file, "att-current-owner", self.jobs, self.root)
        gates = {"report": {"passed": True, "current": True,
                            "attempt_id": "att-report-reaped",
                            "attempt_readiness": "quiescent"}}
        self.assertTrue(T._related_route_identity(
            T.dispatch_contract.parse_registry_metadata(row.split("\t")[5]), route))
        proof = T._prove_route_children(request, route, gates)
        self.assertEqual((proof.status, proof.reason), ("proved", None))

    def test_owner_closure_review_row_does_not_block_terminal_proof(self):
        # F4: a depth-2 review row an owner sealed under `gate_closure:
        # owner-closure` keeps its verdict axis on FAIL (plan §2 row for
        # `_complete_node_locked`) while being the terminal record of a
        # successful owner sweep. The related-row full scan (fb0d43ad) must
        # not reject it the way a literal failure_class comparison would.
        route = self._report_terminal_route()
        row = self._depth2_report_row(
            "done", "att-review-closed", note="completed-marker",
            failure_class="fail", gate_closure="owner-closure",
        )
        self.jobs.write_text(row + "\n", encoding="utf-8")
        request = T.TerminalCommitRequest(
            self.route_file, "att-current-owner", self.jobs, self.root)
        gates = {"report": {"passed": True, "current": True,
                            "attempt_id": "att-review-closed",
                            "attempt_readiness": "quiescent"}}
        proof = T._prove_route_children(request, route, gates)
        self.assertEqual((proof.status, proof.reason), ("proved", None))

    def test_hashless_route_does_not_relate_every_row(self):
        # F5: a route with no route_hash must not treat a row with neither
        # owner nor route aliases as related merely because `None in
        # (None, None)` is True. Without the empty-alias exclusion this
        # raises ValueError (int(None)) instead of classifying the row as
        # simply unrelated.
        route = {"route_id": "rt-hashless", "nodes": [{"id": "owner-terminal",
                 "kind": "capability-owner", "unit": "_kernel/owner",
                 "dispatch_depth": 1, "terminal": True}]}
        metadata = {"attempt_id": "att-unrelated", "note": "dead-launch-error",
                    "failure_class": "runtime-error"}
        self.assertFalse(T._related_route_identity(metadata, route))


class ExactPassClassificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.route_file = self.root / "route.json"
        self.jobs = self.root / "jobs.log"
        self.route = {"route_id": "rt-exact-pass", "route_hash": "sha256:" + "f" * 64,
                      "nodes": [{"id": "child", "dispatch_depth": 2, "terminal": True}],
                      "workflow_contract": {"terminal_nodes": ["child"]}}
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def metadata(self):
        return ("attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                "execution_surface=registered-headless,registered_worker=1,"
                "fallback_hop=same-harness-headless,route_id=rt-exact-pass,"
                "route_hash=sha256:" + "f" * 64 + ",route_node=child,"
                "attempt_id=att-contradiction,note=completed-marker,"
                "failure_class=runtime-error,launch_outcome=never-launched")

    def test_completed_marker_with_runtime_error_is_rejected_downstream(self):
        self.jobs.write_text(f"2026-09-21T00:00:00Z\tdone\t{self.root}\t{self.root}\tchild\t{self.metadata()}\n",
                             encoding="utf-8")
        request = T.TerminalCommitRequest(self.route_file, "att-owner", self.jobs, self.root)
        gates = {"child": {"passed": True, "current": True,
                            "attempt_id": "att-contradiction", "attempt_readiness": "quiescent"}}
        with mock.patch("dispatch_attempt_policy.decide_attempt",
                         side_effect=AssertionError("contradictory marker reached decision")):
            proof = T._prove_route_children(request, self.route, gates)
        self.assertEqual((proof.status, proof.reason, proof.detail),
                         ("rejected", "terminal-marker-not-current", "terminal-attempt-not-pass"))

    def test_readiness_rejects_completed_marker_without_exact_pass_class(self):
        self.jobs.write_text(f"2026-09-21T00:00:00Z\tdone\t{self.root}\t{self.root}\tchild\t{self.metadata()}\n",
                             encoding="utf-8")
        marker = {"attempt_id": "att-contradiction", "registered_worker": True}
        readiness = T.dispatch_contract.completion_attempt_readiness(
            self.route, self.route["nodes"][0], marker, self.jobs)
        self.assertEqual((readiness.state, readiness.reason),
                         ("unverifiable", "marker-attempt-failure-class-not-pass"))


class DeferredAndOwnerClosureVerdictTest(unittest.TestCase):
    """F2: completion-deferred success stays a pass (backlog #6), a still-
    pending deferred row stays not-terminal, independent of the new
    contradiction check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.route_file = self.root / "route.json"
        self.jobs = self.root / "jobs.log"
        self.route = {"route_id": "rt-deferred-verdict", "route_hash": "sha256:" + "1" * 64,
                      "nodes": [{"id": "execute", "terminal": True}],
                      "workflow_contract": {"terminal_nodes": ["execute"]}}
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _row(self, attempt_id, **overrides):
        fields = {
            "attempt_schema_version": "2", "dispatch_depth": "2",
            "transport": "headless", "execution_surface": "registered-headless",
            "registered_worker": "1", "fallback_hop": "same-harness-headless",
            "route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
            "route_node": "execute", "attempt_id": attempt_id,
            "classifier_source": "registered-wrapper-completion-transient-v1",
            "launch_outcome": "reaped-before-publish",
        }
        fields.update(overrides)
        return "2026-09-21T00:00:00Z\tdone\t{}\t{}\texecute\t{}".format(
            self.root, self.root, ",".join(f"{k}={v}" for k, v in fields.items()))

    def test_completed_deferral_is_ready_and_proved(self):
        row = self._row("att-deferred-done", note="completed-marker",
                        failure_class="infrastructure",
                        completion_marker="/artifacts/.runtime/completions/execute.json")
        self.jobs.write_text(row + "\n", encoding="utf-8")
        marker = {"attempt_id": "att-deferred-done", "registered_worker": True}
        readiness = T.dispatch_contract.completion_attempt_readiness(
            self.route, self.route["nodes"][0], marker, self.jobs)
        self.assertEqual((readiness.state, readiness.reason[:0]), ("ready", ""))
        request = T.TerminalCommitRequest(self.route_file, "att-owner", self.jobs, self.root)
        gates = {"execute": {"passed": True, "current": True,
                             "attempt_id": "att-deferred-done", "attempt_readiness": "ready"}}
        proof = T._prove_route_children(request, self.route, gates)
        self.assertEqual((proof.status, proof.reason), ("proved", None))

    def test_pending_deferral_is_not_terminal(self):
        row = self._row("att-deferred-pending", note="completion-deferred",
                        failure_class="infrastructure")
        self.jobs.write_text(row + "\n", encoding="utf-8")
        marker = {"attempt_id": "att-deferred-pending", "registered_worker": True}
        readiness = T.dispatch_contract.completion_attempt_readiness(
            self.route, self.route["nodes"][0], marker, self.jobs)
        self.assertEqual((readiness.state, readiness.reason),
                         ("unverifiable", "marker-attempt-not-terminal"))


class _TerminalCommitFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.route_file = self.root / "route.json"
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.artifact = self.root / "summary.md"
        self.artifact.write_text("verified\n", encoding="utf-8")
        self.route = {
            "route_id": "rt-a3fixture",
            "route_hash": "sha256:" + "a" * 64,
            "nodes": [{"id": "execute", "terminal": True}],
            "workflow_contract": {"terminal_nodes": ["execute"]},
            "capability": "fixture-cap",
            "capability_mode": "default",
        }
        seal_fixture_route(self.route, self.route_file, self.root, self.jobs, "att-a3fixture")
        with self.jobs.open("a") as handle:
            handle.write(f"2026-09-07T00:00:00Z\tdone\t{self.root}\t{self.root}\texecute\t"
                f"attempt_id=att-execute,parent_attempt_id=att-a3fixture,route_id={self.route['route_id']},"
                "route_node=execute,attempt_schema_version=2,dispatch_depth=2,registered_worker=1,"
                "transport=headless,execution_surface=registered-headless,fallback_hop=same-harness-headless,"
                "harness=codex,note=completed-marker,failure_class=pass,launch_outcome=reaped-before-publish\n")
        self.gates = {"execute": {"passed": True, "evidence": str(self.artifact),
            "node_id": "execute", "attempt_id": "att-execute", "completion_gate": "code-execute",
            "marker_digest": "a" * 64, "evidence_digest": "b" * 64}}

    def tearDown(self):
        self.tmp.cleanup()

    def request(self):
        return T.TerminalCommitRequest(self.route_file, "att-a3fixture", self.jobs, self.root)

    def _slot(self):
        return T._commit_state_path(self.request()).parent

    def patch_settle(self, *, producer=False):
        proof = T.TerminalProof("proved", gates=self.gates)
        topology = mock.patch.object(T, "producer_lifecycle_applies", return_value=producer)
        authority = mock.patch.object(T, "prove_terminal_authority", return_value=proof)
        route_mod = patch_split(T, "_route_module")
        route_mod.return_value.terminal_gate_observation.return_value = self.gates
        return mock.patch.multiple(T, _route_module=route_mod.return_value), topology, authority

    def services(self, calls=None, finalize=None):
        calls = calls if calls is not None else []
        def close(*args, **kwargs):
            calls.append("close")
        def finish(*args, **kwargs):
            calls.append("finalize")
            if finalize is not None:
                return finalize()
        def seal(**kwargs):
            calls.append("envelope")
            return T._default_seal_envelope(**kwargs)
        return T.TerminalCommitServices(close_route=close, finalize_exact_cycle=finish,
                                        seal_envelope=seal), calls


class TerminalCommitHappyPathTest(_TerminalCommitFixture):
    def test_canonical_terminal_route_closes_finalizes_and_seals_without_owner_turn(self):
        calls = []
        services, calls = self.services(calls)
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            result = T.settle_terminal_commit(self.request(), services)
        self.assertEqual(result.result, "completed")
        self.assertEqual(calls, ["close", "envelope"])
        state = json.loads((T._commit_state_path(self.request())).read_text(encoding="utf-8"))
        self.assertEqual(state["state"], "owner-envelope-sealed")
        self.assertEqual(len(list((T._commit_state_path(self.request()).parent).glob("owner-envelope.*"))), 2)


class TerminalReasonVocabularyTest(_TerminalCommitFixture):
    def test_terminal_reasons_is_exactly_the_nine_prd_values(self):
        self.assertEqual(T.TERMINAL_REASONS, frozenset({
            "route-identity-unverified", "terminal-marker-not-current", "child-not-quiescent",
            "producer-binding-required", "producer-binding-mismatch", "route-close-failed",
            "producer-finalize-failed", "transaction-conflict", "recovery-unavailable",
        }))


class TerminalCommitErrorEvidenceTest(_TerminalCommitFixture):
    """D2 (2026-09-27 owner decision): the shared next-action evidence a
    session supervisor's top-level handler attaches to an escaped
    `TerminalCommitError`, instead of discarding `code`/`detail`."""

    def test_evidence_includes_the_terminal_slot_when_the_route_is_readable(self):
        with self.assertRaises(T.TerminalCommitError) as caught:
            T.load_producer_binding(artifact_root=self.root, route_id=self.route["route_id"],
                                    owner_attempt_id="att-a3fixture")
        exc = caught.exception
        binding_path = T.producer_binding_path(self.root, self.route["route_id"], "att-a3fixture")
        self.assertTrue(exc.detail.startswith(
            "not published at owner launch; next: the owner re-runs artifact_producer.py begin --require-cycle"))
        self.assertTrue(exc.detail.endswith(str(binding_path)))
        evidence = T.terminal_commit_error_evidence(
            exc, route_file=self.route_file, route_id=self.route["route_id"],
            owner_attempt_id="att-a3fixture")
        self.assertEqual(evidence["code"], "producer-binding-required")
        self.assertTrue(evidence["detail"].startswith(
            "not published at owner launch; next: the owner re-runs artifact_producer.py begin --require-cycle"))
        self.assertNotIn("route_file", evidence)
        self.assertEqual(evidence["terminal_slot"],
                         str(T.terminal_slot(self.root, self.route["route_id"], "att-a3fixture")))

    def test_evidence_never_raises_when_the_route_file_is_unreadable(self):
        exc = T.TerminalCommitError("transaction-conflict", "fixture-detail")
        missing_route = self.root / "does-not-exist.json"
        evidence = T.terminal_commit_error_evidence(
            exc, route_file=missing_route, route_id="rt-whatever", owner_attempt_id="att-whatever")
        self.assertEqual(evidence["code"], "transaction-conflict")
        self.assertEqual(evidence["detail"], "fixture-detail")
        self.assertNotIn("route_file", evidence)
        self.assertNotIn("terminal_slot", evidence)

    def test_detail_is_truncated_to_240_chars(self):
        exc = T.TerminalCommitError("recovery-unavailable", "x" * 5000)
        evidence = T.terminal_commit_error_evidence(
            exc, route_file=self.route_file, route_id=self.route["route_id"],
            owner_attempt_id="att-a3fixture")
        self.assertEqual(len(evidence["detail"]), 240)


class MaterialEnvelopeTest(_TerminalCommitFixture):
    def test_primary_selection_rules_and_dash_never_passes(self):
        binding = {"primary": str(self.artifact)}
        self.assertEqual(T.select_primary_artifact(self.route, self.gates, binding, artifact_root=self.root), self.artifact)
        self.assertEqual(T.select_primary_artifact(self.route, self.gates, {}, artifact_root=self.root), self.artifact)
        empty = self.root / "empty"
        empty.touch()
        invalid_route = dict(self.route, workflow_contract={"terminal_nodes": ["missing"]})
        for candidate in (empty, self.root / "missing"):
            self.assertIsNone(T.select_primary_artifact(invalid_route, {},
                                                        {"primary": str(candidate)}, artifact_root=self.root))
        route_without_evidence = dict(self.route, workflow_contract={"terminal_nodes": ["missing"]})
        self.assertIsNone(T.select_primary_artifact(route_without_evidence, {}, {}, artifact_root=self.root))
        self.assertIsNone(T.select_primary_artifact(route_without_evidence, {}, {}, artifact_root=self.root))


class CrashReplayMatrixTest(_TerminalCommitFixture):
    def test_each_named_crash_checkpoint_replays_same_transaction_at_most_once(self):
        for checkpoint in ("claim-after", "close-after"):
            with self.subTest(checkpoint=checkpoint):
                self.setUp()
                calls = []
                services, calls = self.services(calls)
                services = T.TerminalCommitServices(close_route=services.close_route,
                                                    finalize_exact_cycle=services.finalize_exact_cycle,
                                                    seal_envelope=services.seal_envelope,
                                                    crash_after=checkpoint)
                owner = owner_route_binding.OwnerRouteBinding(
                    str(self.route_file), self.route["route_id"], self.route["route_hash"])
                with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
                     mock.patch.object(T, "validate_owner_route", return_value=owner), \
                     mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
                     patch_split(T, "_route_module") as route_module:
                    route_module.return_value.terminal_gate_observation.return_value = self.gates
                    first = T.settle_terminal_commit(self.request(), services)
                    second = T.settle_terminal_commit(self.request(), T.TerminalCommitServices(
                        close_route=services.close_route, finalize_exact_cycle=services.finalize_exact_cycle,
                        seal_envelope=services.seal_envelope))
                self.assertEqual(first.result, "recoverable")
                self.assertEqual(second.result, "completed")
                self.assertLessEqual(calls.count("close"), 1)
                self.assertLessEqual(calls.count("envelope"), 1)
                self.assertEqual(json.loads(T._commit_state_path(self.request()).read_text())["state"],
                                 "owner-envelope-sealed")
                self.tearDown()


class ForwardRecoveryTest(_TerminalCommitFixture):
    def test_non_producer_replay_never_calls_finalize(self):
        calls = []
        failures = [True]
        def flaky_finalize():
            if failures.pop(0):
                raise T.TerminalCommitError("producer-finalize-failed", "fixture")
        binding = T.ProducerBindingResult("loaded", self.root / "binding", {
            "cycle_id": "cyc-a3fixture", "route_hash": self.route["route_hash"]}, "sha256:" + "b" * 64)
        services, calls = self.services(calls, flaky_finalize)
        owner = owner_route_binding.OwnerRouteBinding(
            str(self.route_file), self.route["route_id"], self.route["route_hash"])
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            first = T.settle_terminal_commit(self.request(), services)
            state = json.loads(T._commit_state_path(self.request()).read_text())
            second = T.settle_terminal_commit(self.request(), services)
        self.assertEqual(first.result, "completed")
        self.assertEqual(state["state"], "owner-envelope-sealed")
        self.assertEqual(second.result, "completed")
        self.assertEqual(calls.count("close"), 1)
        self.assertEqual(calls.count("finalize"), 0)


class HeldAdmissionLockTest(unittest.TestCase):
    """A producer step that meets a busy admission lock is a recoverable finalize failure.

    The settle path turns `producer-finalize-failed` into `recoverable` (the replay tests above),
    so the reaper, join or an explicit `finish` try again; this pins the lock side with a real flock.
    """

    HOLDER = ("import fcntl, os, sys, time\n"
              "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
              "fcntl.flock(fd, fcntl.LOCK_EX)\n"
              "print('held', flush=True)\n"
              "time.sleep(30)\n")

    def test_finalize_under_a_held_admission_lock_is_recoverable_not_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_path = artifact_admission._lock_file_path(root)
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            holder = subprocess.Popen([sys.executable, "-c", self.HOLDER, str(lock_path)],
                                      stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                probe = os.open(str(lock_path), os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(probe)
                with self.assertRaises(T.TerminalCommitError) as caught:
                    T._producer_operation(artifact_admission._acquire_lock, root, 0.3)
                self.assertEqual(caught.exception.code, "producer-finalize-failed")
            finally:
                holder.kill()
                holder.wait()
                holder.stdout.close()
            fd = T._producer_operation(artifact_admission._acquire_lock, root, 0.3)  # the retry succeeds
            artifact_admission._release_lock(root, fd)


class ForwardRecoveryIdentityMismatchTest(_TerminalCommitFixture):
    """A82-7/§13.53.5: forward recovery re-entry recomputes the exact
    terminal identity instead of trusting a stored state string. If the
    current route/marker/binding no longer produces the same
    `terminal_commit_id` the durable record holds, that is
    `transaction-conflict` with zero mutation -- never a silent PASS."""

    def test_marker_set_drift_after_claim_is_a_transaction_conflict_not_a_silent_pass(self):
        owner = owner_route_binding.OwnerRouteBinding(
            str(self.route_file), self.route["route_id"], self.route["route_hash"])
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            services = T.TerminalCommitServices(
                close_route=lambda *a, **k: None,
                finalize_exact_cycle=lambda *a, **k: None,
                seal_envelope=lambda **k: None,
                crash_after="close-after",
            )
            first = T.settle_terminal_commit(self.request(), services)
            self.assertEqual(first.result, "recoverable")
            path = T._commit_state_path(self.request())
            self.assertEqual(json.loads(path.read_text())["state"], "route-closed")
            before = path.read_text(encoding="utf-8")
            # The durable claim now reflects one marker set (recorded at
            # "route-closed"). Simulate drift on the forward-recovery
            # re-entry, which no longer goes through `prove_terminal_authority`
            # (mocked "proved" above) but through `_reverify_forward_recovery`:
            # a different set of terminal gates observed on re-entry (e.g. a
            # different attempt clobbered the marker between claim and
            # retry) must not be waved through as the same commit.
            route_module.return_value.terminal_gate_observation.return_value = {
                "execute": dict(self.gates["execute"], attempt_id="att-drifted")
            }
            second = T.settle_terminal_commit(self.request(), T.TerminalCommitServices(
                close_route=lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("close must not run on identity mismatch")),
                finalize_exact_cycle=lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("finalize must not run on identity mismatch")),
                seal_envelope=lambda **k: (_ for _ in ()).throw(
                    AssertionError("seal must not run on identity mismatch")),
            ))
        self.assertEqual(second.result, "recoverable")
        self.assertEqual(second.reason, "transaction-conflict")
        after = path.read_text(encoding="utf-8")
        self.assertEqual(before, after)


class EnvelopeReplayReverificationTest(_TerminalCommitFixture):
    """A82-10/§13.53.6: replaying an `owner-envelope-sealed` state must
    re-verify the envelope and its sealed primary artifact, not just observe
    that `owner-envelope.txt` exists on disk."""

    def _seal_once(self):
        owner = owner_route_binding.OwnerRouteBinding(
            str(self.route_file), self.route["route_id"], self.route["route_hash"])
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            services = T.TerminalCommitServices(
                close_route=lambda *a, **k: None,
                finalize_exact_cycle=lambda *a, **k: None,
                seal_envelope=T._default_seal_envelope,
            )
            first = T.settle_terminal_commit(self.request(), services)
        self.assertEqual(first.result, "completed")
        return owner

    def test_unchanged_primary_replays_completed(self):
        owner = self._seal_once()
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            second = T.settle_terminal_commit(self.request(), T.TerminalCommitServices())
        self.assertEqual(second.result, "completed")

    def _replay(self, owner):
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "validate_owner_route", return_value=owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            return T.settle_terminal_commit(self.request(), T.TerminalCommitServices())

    def test_primary_content_change_after_seal_is_news_beside_the_stored_envelope(self):
        """§45 D-127: the sealed envelope is delivered as stored; an edited report is information."""
        owner = self._seal_once()
        stored = (self._slot() / "owner-envelope.txt").read_text()
        # Mutate the sealed primary artifact's bytes after sealing.
        self.artifact.write_text("tampered after seal\n", encoding="utf-8")
        second = self._replay(owner)
        self.assertEqual((second.result, second.reason), ("completed", None))
        self.assertEqual(second.detail, "primary-changed-after-seal")
        self.assertEqual(second.envelope_text, stored)
        # A report that went away is the other piece of news.
        self.artifact.unlink()
        third = self._replay(owner)
        self.assertEqual((third.result, third.detail), ("completed", "primary-missing-after-seal"))
        self.assertEqual(third.envelope_text, stored)

    def test_a_tampered_stored_envelope_is_still_a_conflict(self):
        owner = self._seal_once()
        (self._slot() / "owner-envelope.txt").write_text("artifact: elsewhere\nverdict: PASS\nblocker: none\n")
        second = self._replay(owner)
        self.assertEqual((second.result, second.reason, second.detail),
                         ("recoverable", "transaction-conflict", "envelope-content-mismatch"))


class CleanupScopeDurabilityTest(_TerminalCommitFixture):
    def intent(self, state_root):
        import dispatch_budget_record as budget
        claim = budget.claim_terminal_handoff(state_root, owner_attempt_id="att-owner",
                                               route_hash="hash", child_attempt_ids=[], continuation_ordinal=10)
        return budget.convert_claim_to_prompt_intent(state_root, claim, prompt="cleanup",
                    cleanup_scope={"route_id": "route", "owner_attempt_id": "att-owner"})

    def test_missing_scope_sidecar_after_crash_still_restricts_owner(self):
        state_root = self.root / "state"
        self.intent(state_root)
        (state_root / "terminal-handoffs/v1/att-owner/10/cleanup-scope.json").unlink()
        scope = T.load_active_cleanup_scope(state_root, "att-owner")
        self.assertEqual(scope.route_id, "route")
        self.assertEqual(T.cleanup_tool_permission(scope, tool="Bash", arguments={"command":"git status; touch /tmp/escape"},
            cwd=self.root, owner_attempt_id="att-owner", route_id="route").verdict, "denied-operation")

    def test_scope_identity_tamper_is_not_unrestricted_absence(self):
        state_root = self.root / "state"
        self.intent(state_root)
        path = state_root / "terminal-handoffs/v1/att-owner/10/prompt-intent.json"
        value = json.loads(path.read_text())
        value["cleanup_scope"]["allowed_write_roots"] = ["/"]
        path.write_text(json.dumps(value))
        with self.assertRaises(T.TerminalCommitError):
            T.load_active_cleanup_scope(state_root, "att-owner")

    def test_cleanup_scope_rejects_current_context_identity_drift(self):
        scope = T.CleanupScope(
            artifact_root=self.root,
            route_id="route-1",
            owner_attempt_id="att-owner",
            route_hash="sha256:route",
            terminal_commit_id="commit-1",
            claim_id="claim-1",
            intent_id="intent-1",
            allowed_operations=("read",),
            allowed_read_roots=(self.root,),
        )
        denied = T.authorize_cleanup_operation(
            scope, operation="read", target=self.root / "evidence.md",
            route_id="route-1", cycle_id=None,
            owner_attempt_id="att-owner", route_hash="sha256:other",
            terminal_commit_id="commit-1", claim_id="claim-1", intent_id="intent-1",
        )
        self.assertEqual(denied.verdict, "denied-identity")
        allowed = T.authorize_cleanup_operation(
            scope, operation="read", target=self.root / "evidence.md",
            route_id="route-1", cycle_id=None,
            owner_attempt_id="att-owner", route_hash="sha256:route",
            terminal_commit_id="commit-1", claim_id="claim-1", intent_id="intent-1",
        )
        self.assertEqual(allowed.verdict, "allowed")


class ProducerBindingMatrixTest(_TerminalCommitFixture):
    def test_required_not_applicable_foreign_and_stale_bindings_fail_closed(self):
        request = self.request()
        with mock.patch.object(T, "validate_owner_route", side_effect=T.TerminalCommitError("producer-binding-required")):
            self.assertEqual(T.prove_terminal_authority(request).reason, "producer-binding-required")
        self.assertEqual(T._proof_failure("owner-route-mismatch").reason, "route-identity-unverified")
        self.assertEqual(T._proof_failure("producer-binding-mismatch").reason, "producer-binding-mismatch")


def _open_cycle_fixture(root, route, cycle_id):
    cycle_dir = root / ".runtime/artifact-producer/v1/cycles"
    cycle_dir.mkdir(parents=True, exist_ok=True)
    filler = (cycle_id.rsplit("_", 1)[-1] + "0" * 32)[:32]
    (cycle_dir / f"{cycle_id}.json").write_text(json.dumps({
        "route_id": route["route_id"], "route_hash": route["route_hash"],
        "cycle_id": cycle_id, "state": "open",
        "campaign_id": "camp_" + filler, "producer_id": "prod_" + filler,
    }), encoding="utf-8")


class LauncherPreparedCycleBindingTest(_TerminalCommitFixture):
    """R1 (2026-09-27 owner decision, D1): a runtime-v1 launcher's
    `prepare_route_artifact_env(start=True)` opens the route's cycle before
    the owner attempt row exists, so the owner's own `producer.begin()` never
    runs its "publish immediately after begin" step (PRD SS13.36.2(1)).

    At this call site the pre-existing outer `except TerminalCommitError`
    in `settle_terminal_commit` already turned the resulting
    `load_producer_binding` failure into a durably-recorded `ineligible`
    result (E1: `08:12:12 reason=producer-binding-required` was recorded, not
    a crash) -- the route/cycle then simply never closed, because nothing
    else in that call chain could write the missing binding (D1's root
    cause). The actual uncaught crash (E3) happened one layer up, in
    `claude-session-supervisor.py`'s `prepare_cleanup_handoff`, which is
    covered separately in `claude_session_supervisor.test.py`.
    `test_missing_binding_without_the_fix_stays_ineligible_forever` pins the
    pre-fix baseline at this layer; `test_missing_binding_is_self_healed_not_raised`
    is the fixed behavior.
    """

    def setUp(self):
        super().setUp()
        self.cycle_id = "cyc_" + "e" * 32
        _open_cycle_fixture(self.root, self.route, self.cycle_id)
        self.identity_patch = mock.patch.object(
            T.artifact_lifecycle, "read_root_identity",
            return_value=SimpleNamespace(repository_id="repo_x", artifact_root_id="root_y"))
        self.identity_patch.start()
        self.addCleanup(self.identity_patch.stop)
        self.owner = owner_route_binding.OwnerRouteBinding(
            str(self.route_file), self.route["route_id"], self.route["route_hash"])

    def _settle(self, services):
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "validate_owner_route", return_value=self.owner), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=True), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            return T.settle_terminal_commit(self.request(), services)

    def test_missing_binding_is_ineligible_without_settlement_write(self):
        binding_path = T.producer_binding_path(self.root, self.route["route_id"], "att-a3fixture")
        self.assertFalse(binding_path.exists())
        services, _ = self.services()
        result = self._settle(services)
        self.assertEqual((result.result, result.reason), ("ineligible", "producer-binding-required"))
        self.assertFalse(binding_path.exists())
        cycles = list((self.root / ".runtime/artifact-producer/v1/cycles").glob("*.json"))
        self.assertEqual(len(cycles), 1)


class SettleOwnerCompletionLauncherShapeTest(_TerminalCommitFixture):
    """Settlement does not publish a binding, even on the owner path."""

    def setUp(self):
        super().setUp()
        self.cycle_id = "cyc_" + "f" * 32
        _open_cycle_fixture(self.root, self.route, self.cycle_id)
        self.identity_patch = mock.patch.object(
            T.artifact_lifecycle, "read_root_identity",
            return_value=SimpleNamespace(repository_id="repo_x", artifact_root_id="root_y"))
        self.identity_patch.start()
        self.addCleanup(self.identity_patch.stop)
        lines = self.jobs.read_text().splitlines()
        for index, line in enumerate(lines):
            fields = line.split("\t")
            meta = T.dispatch_contract.parse_registry_metadata(fields[5])
            if meta.get("attempt_id") != "att-a3fixture":
                continue
            meta.update(attempt_schema_version="2", execution_surface="registered-headless",
                        transport="headless", fallback_hop="same-harness-headless",
                        failure_class="pass", note="completed-supervisor",
                        workflow_completion="runtime-v1", launch_outcome="reaped-before-publish")
            fields[1] = "done"
            fields[5] = ",".join(f"{k}={v}" for k, v in meta.items())
            lines[index] = "\t".join(fields)
        self.jobs.write_text("\n".join(lines) + "\n")
        from dispatch_completion_join import exact_attempt_row
        self.owner_meta = exact_attempt_row(self.jobs, "att-a3fixture").metadata

    def test_launcher_shape_does_not_write_binding(self):
        binding_path = T.producer_binding_path(self.root, self.route["route_id"], "att-a3fixture")
        self.assertFalse(binding_path.exists())
        result = T.settle_owner_completion(self.jobs, "done", self.owner_meta)
        self.assertIsNotNone(result)
        self.assertNotEqual(result.result, "completed", result)
        self.assertFalse(binding_path.exists())
        self.assertEqual(len(list((self.root / ".runtime/artifact-producer/v1/cycles").glob("*.json"))), 1)


class QuickWorkerTypeAxesTest(unittest.TestCase):
    """`validate_owner_route`'s quick branch admits `frame` as well as `owner`.

    Quick is a three-node route and both worker types terminate through here.
    Assuming `one-shot` made every frame leg's termination fail as
    `route-identity-unverified: quick-owner-tuple` -- the row named `frame`,
    the derived tuple named `one-shot`, and the two could never agree.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "core").mkdir(parents=True, exist_ok=True)
        (self.base / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        self._previous = {key: os.environ.get(key)
                          for key in ("AGENT_HOME", "AGENT_DISPATCH_JOBS", "XDG_STATE_HOME")}
        os.environ["AGENT_HOME"] = str(self.base)
        os.environ["XDG_STATE_HOME"] = str(self.base / "state")
        state_jobs = self.base / "state" / "jobs.log"
        state_jobs.parent.mkdir(parents=True, exist_ok=True)
        state_jobs.write_text("", encoding="utf-8")
        os.environ["AGENT_DISPATCH_JOBS"] = str(state_jobs)
        self.addCleanup(self._restore)
        self.route_file = self.base / "quick-route.json"
        self.route = ROUTE.compile_route(
            "autopilot-code", "dev", "quick", ROUTE.ROOT, ROUTE.ROOT,
            predicates=[], transport=None, tracking="tracked",
            tracked_gate_evidence={
                "spec_read": {"satisfied": True, "source": "canonical-prd-sha256"},
                "drift_verdict": "within-spec", "workflow_mode": "tracked",
                "artifact_guard": {"satisfied": True, "source": "conductor-prechecked"}},
            registered_headless_evidence={"candidates": [
                {"harness": harness, "transport": "headless",
                 "surface": "registered-headless", "status": "supported",
                 "probe_source": "fixture-probe", "probe_time": "2026-07-20T00:00:00Z"}
                for harness in ("codex", "claude")]})
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")
        self.jobs = self.base / "jobs.log"

    def _restore(self):
        for key, value in self._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def registered_row(self, node_id, worker_type, attempt):
        """One registered quick worker row, sealing the node's complete tuple.

        No `owner_route_*` fields: a quick worker seals its identity in the
        `route_*` fields instead, which is exactly the path that reaches the
        quick branch of `validate_owner_route`.
        """
        node = next(n for n in self.route["nodes"] if n["id"] == node_id)
        scope = node["write_scope"]
        meta = ",".join([
            f"attempt_id={attempt}", f"worker_type={worker_type}", "dispatch_depth=1",
            "registered_worker=1", "harness=codex", "capability=autopilot-code",
            "capability_mode=dev", "intensity=quick",
            f"route_file={self.route_file}", f"route_id={self.route['route_id']}",
            f"route_hash={self.route['route_hash']}", f"route_node={node_id}",
            f"registry_digest={self.route['registry_digest']}",
            "write_scope=" + (";".join(scope) if isinstance(scope, list) else str(scope)),
            f"completion_gate={node['completion_gate']}",
        ])
        self.jobs.write_text("\t".join([
            "2026-09-10T00:00:00Z", "open", str(ROUTE.ROOT), str(ROUTE.ROOT),
            f"quick-{node_id}", meta]) + "\n", encoding="utf-8")
        return attempt

    def test_a_frame_leg_row_derives_its_own_tuple_and_the_owner_row_is_unchanged(self):
        for node_id, worker_type in (("one-shot", "owner"), ("frame", "frame"),
                                     ("frame-alternative", "frame")):
            with self.subTest(node_id=node_id):
                attempt = self.registered_row(node_id, worker_type, f"att-quick-{node_id}")
                owner = T.validate_owner_route(jobs=self.jobs, route_file=self.route_file,
                                               owner_attempt_id=attempt)
                self.assertEqual(owner.route_id, self.route["route_id"])
                self.assertEqual(owner.route_hash, self.route["route_hash"])
                self.assertEqual(owner.route_file, str(self.route_file.resolve()))

    def test_a_completed_deferred_quick_owner_row_is_accepted(self):
        """C8 (S3a): the `done` branch's atomic pass check now goes through
        `verdict_pass`, so a marker-bound deferred owner row (failure_class
        stays `infrastructure`, only note/completion_marker prove success) is
        accepted instead of refused as `quick-owner-axes`."""
        node_id, worker_type, attempt = "one-shot", "owner", "att-quick-deferred"
        self.registered_row(node_id, worker_type, attempt)
        deferred_row = self.jobs.read_text(encoding="utf-8").rstrip("\n").replace(
            "\topen\t", "\tdone\t",
        ) + (",note=completed-marker,failure_class=infrastructure"
             ",classifier_source=registered-wrapper-completion-transient-v1"
             ",completion_marker=/artifacts/.runtime/completions/one-shot.json") + "\n"
        self.jobs.write_text(deferred_row, encoding="utf-8")
        owner = T.validate_owner_route(jobs=self.jobs, route_file=self.route_file,
                                       owner_attempt_id=attempt)
        self.assertEqual(owner.route_id, self.route["route_id"])

    def test_a_worker_type_outside_the_widened_pair_is_still_refused(self):
        """Widened to `{owner, frame}`, not opened. A `review` or `stage` row
        holding the same otherwise-valid tuple must still fail closed."""
        for worker_type in ("review", "stage", ""):
            with self.subTest(worker_type=worker_type):
                attempt = self.registered_row("frame", worker_type, "att-quick-other")
                with self.assertRaises(T.TerminalCommitError) as caught:
                    T.validate_owner_route(jobs=self.jobs, route_file=self.route_file,
                                           owner_attempt_id=attempt)
                self.assertEqual((caught.exception.code, caught.exception.detail),
                                 ("route-identity-unverified", "quick-owner-axes"))

    def test_a_record_with_a_null_node_list_is_a_typed_refusal_not_a_type_error(self):
        """The quick axis reads the record's nodes before verification; a broken record (`"nodes": null`)
        is refused in the typed form, never a TypeError out of the commit."""
        attempt = self.registered_row("one-shot", "owner", "att-quick-null-nodes")
        broken = json.loads(self.route_file.read_text(encoding="utf-8"))
        broken["nodes"] = None
        self.route_file.write_text(json.dumps(broken), encoding="utf-8")
        with self.assertRaises(T.TerminalCommitError):
            T.validate_owner_route(jobs=self.jobs, route_file=self.route_file, owner_attempt_id=attempt)

    def test_a_frame_row_naming_the_wrong_node_is_a_tuple_refusal(self):
        """The row's `route_node` is what the tuple is derived from, so a frame
        row whose sealed gate/scope belong to another node cannot pass."""
        node = next(n for n in self.route["nodes"] if n["id"] == "frame")
        attempt = self.registered_row("frame", "frame", "att-quick-crossed")
        crossed = self.jobs.read_text(encoding="utf-8").replace(
            f"completion_gate={node['completion_gate']}", "completion_gate=quick-complete")
        self.jobs.write_text(crossed, encoding="utf-8")
        with self.assertRaises(T.TerminalCommitError) as caught:
            T.validate_owner_route(jobs=self.jobs, route_file=self.route_file,
                                   owner_attempt_id=attempt)
        self.assertEqual((caught.exception.code, caught.exception.detail),
                         ("route-identity-unverified", "quick-owner-tuple"))


class OwnerCompletionStateTest(_TerminalCommitFixture):
    """plan.md item 8: `owner_completion_state` types the not-claimed-checkpoint
    finishing gate instead of collapsing every non-complete case into the old
    unconditional `owner_completion_pending() -> True`."""

    def _metadata(self, **overrides):
        meta = {
            "workflow_completion": "runtime-v1", "worker_type": "owner",
            "dispatch_depth": "1", "attempt_id": "att-a3fixture",
            "failure_class": "pass",
        }
        meta.update(overrides)
        return meta

    def test_owner_completion_judgment_runs_inside_a_passive_registry_scope(self):
        import dispatch_registry_cache
        observed = []

        def scoped(_jobs, _status, _metadata):
            observed.append(dispatch_registry_cache.registry_scope_active())
            return T.CompletionState("not-applicable")

        with mock.patch.object(T, "_owner_completion_state_scoped", side_effect=scoped):
            result = T.owner_completion_state(self.jobs, "done", self._metadata())
        self.assertEqual(result.state, "not-applicable")
        self.assertEqual(observed, [True])

    def test_completion_state_blocked_on_attempt_not_current(self):
        # A later attempt already claimed this route node -- this attempt can
        # never complete, so the caller must stop waiting on it, not retry
        # forever the way a bare `pending`/True would.
        gates = {"execute": {"passed": False, "reason": "completion-attempt-not-current"}}
        with patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = gates
            state = T.owner_completion_state(self.jobs, "done", self._metadata())
            self.assertEqual((state.state, state.reason),
                              ("blocked", "completion-attempt-not-current"))
            self.assertFalse(T.owner_completion_pending(self.jobs, "done", self._metadata()))

    def test_completion_state_evidence_revised_unrecorded_is_blocked(self):
        # SD-154 I-5: the retired `completion-evidence-hash-mismatch` reason is
        # `completion-evidence-revised-unrecorded` now (owner recovers with
        # `capability-route.py revise`, not by treating the row as a dead end).
        gates = {"execute": {"passed": False, "reason": "completion-evidence-revised-unrecorded"}}
        with patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = gates
            state = T.owner_completion_state(self.jobs, "done", self._metadata())
        self.assertEqual((state.state, state.reason),
                          ("blocked", "completion-evidence-revised-unrecorded"))

    def test_completion_state_marker_absent_stays_pending(self):
        # Cannot be proven permanent -- the marker may simply not be written
        # yet, so this must keep retrying, not be reported as a dead end.
        gates = {"execute": {"passed": False, "reason": "completion-marker-absent"}}
        with patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = gates
            state = T.owner_completion_state(self.jobs, "done", self._metadata())
            self.assertEqual((state.state, state.reason),
                              ("pending", "completion-marker-absent"))
            self.assertTrue(T.owner_completion_pending(self.jobs, "done", self._metadata()))

    def test_completion_state_not_applicable_for_non_runtime_v1_row(self):
        state = T.owner_completion_state(
            self.jobs, "done", self._metadata(workflow_completion="")
        )
        self.assertEqual(state.state, "not-applicable")

    def test_not_yet_proven_gate_reasons_stay_pending(self):
        # F3b: the readiness/fence vocabulary added by this change
        # (registry-unreadable, marker-attempt-not-terminal,
        # marker-attempt-failure-class-not-pass) must never be a member of
        # `_PROVEN_BLOCKED_GATE_REASONS` -- only a later-attempt fence or an
        # evidence-hash mismatch may prove a permanent block (plan §4).
        for reason in ("registry-unreadable", "marker-attempt-not-terminal",
                       "marker-attempt-failure-class-not-pass"):
            with self.subTest(reason=reason):
                gates = {"execute": {"passed": False, "reason": reason}}
                with patch_split(T, "_route_module") as route_module:
                    route_module.return_value.terminal_gate_observation.return_value = gates
                    state = T.owner_completion_state(self.jobs, "done", self._metadata())
                self.assertEqual(state.state, "pending")
                self.assertEqual(state.reason, reason)
        self.assertEqual(T._PROVEN_BLOCKED_GATE_REASONS,
                         {"completion-attempt-not-current", "completion-evidence-revised-unrecorded"})

    def test_no_commit_gate_receives_complete_snapshot_and_rejects_stale_selection(self):
        import dispatch_registry_cache as registry

        owner_line = ("job\tdone\t/repo\t/wt\towner\t"
                      "attempt_id=att-a,attempt_schema_version=2,worker_type=owner\n")
        prerequisite_line = ("job\tdone\t/repo\t/wt\tprerequisite\t"
                             "attempt_id=att-prereq,attempt_schema_version=2\n")
        self.jobs.write_text(owner_line + prerequisite_line, encoding="utf-8")
        rows = registry.registry_view(self.jobs).select_rows(attempt_id="att-a")
        request = SimpleNamespace(route_file=self.route_file, jobs=self.jobs)
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")
        with mock.patch.object(T, "_historical_request", return_value=request), \
             mock.patch.object(T, "_completion_request", return_value=request), \
             mock.patch.object(T, "_commit_state_path", return_value=self.root / "missing-commit.json"), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = {
                "execute": {"passed": True}}
            state = T.owner_completion_state(
                self.jobs, "done", self._metadata(attempt_id="att-a"),
                selected_registry_rows=rows)
            self.assertEqual(state.state, "pending")
            kwargs = route_module.return_value.terminal_gate_observation.call_args.kwargs
            snapshot = kwargs["registry_snapshot"]
            self.assertTrue(snapshot.complete)
            self.assertEqual(len(snapshot.view.records), 2,
                             "the bounded owner row must not stand in for the full registry")
            self.assertEqual(snapshot.lines, (owner_line.rstrip("\n"), prerequisite_line.rstrip("\n")))

            stale_rows = [(list(rows[0][0]), dict(rows[0][1]))]
            stale_rows[0][0][1] = "open"
            changed = T.owner_completion_state(
                self.jobs, "done", self._metadata(attempt_id="att-a"),
                selected_registry_rows=stale_rows)
            self.assertEqual(changed.state, "unknown")
            self.assertEqual(changed.reason, "registry-generation-changed")
            self.assertEqual(route_module.return_value.terminal_gate_observation.call_count, 1)

    def test_owner_classifications_share_one_read_per_readiness_pass(self):
        import dispatch_registry_cache as registry

        def row(attempt):
            return (f"job\tdone\t/repo\t/wt\towner\tattempt_id={attempt},"
                    "attempt_schema_version=2,worker_type=owner\n")

        self.jobs.write_text(row("att-a") + row("att-b"), encoding="utf-8")
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")
        request = SimpleNamespace(route_file=self.route_file, jobs=self.jobs)
        metadata = [self._metadata(attempt_id=attempt) for attempt in ("att-a", "att-b")]
        selections = [registry.registry_view(self.jobs).select_rows(
            attempt_id=item["attempt_id"]) for item in metadata]
        # Each standalone classification observes its own generation. Inside the
        # timestamp-racy window after the write that observation reads the bytes.
        with mock.patch.object(T, "_historical_request", return_value=request), \
             mock.patch.object(T, "_completion_request", return_value=request), \
             mock.patch.object(T, "_commit_state_path", return_value=self.root / "missing-commit.json"), \
             mock.patch.object(registry, "_SETTLED_NS", 10**18), \
             mock.patch.object(registry, "_SETTLED_FINE_NS", 10**18), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = {
                "execute": {"passed": True}}
            registry.reset_metrics()
            for item, selected in zip(metadata, selections):
                self.assertEqual(T.owner_completion_state(
                    self.jobs, "done", item, selected_registry_rows=selected).state,
                    "pending")
            repeated_reads = registry.metrics_snapshot()["content_reads"]
            self.assertEqual(repeated_reads, 2,
                             "separate standalone classifications each acquire their own generation")

            registry.reset_metrics()
            snapshots = []
            route_module.return_value.terminal_gate_observation.side_effect = (
                lambda _route, **kwargs: (
                    snapshots.append(kwargs["registry_snapshot"])
                    or {"execute": {"passed": True}}))
            with registry.registry_read_scope():
                pass_view = registry.registry_view(self.jobs)
                for item in metadata:
                    selected = pass_view.select_rows(attempt_id=item["attempt_id"])
                    self.assertEqual(T.owner_completion_state(
                        self.jobs, "done", item, selected_registry_rows=selected).state,
                        "pending")
            self.assertEqual(registry.metrics_snapshot()["content_reads"], 1)
            self.assertEqual(len(snapshots), 2)
            self.assertTrue(all(snapshot.view is pass_view for snapshot in snapshots))
            self.assertEqual(len({snapshot.signature for snapshot in snapshots}), 1)

    def test_registry_change_after_selection_keeps_gate_pinned_then_requires_fresh_generation(self):
        import dispatch_registry_cache as registry

        owner_line = ("job\tdone\t/repo\t/wt\towner\t"
                      "attempt_id=att-a,attempt_schema_version=2,worker_type=owner\n")
        self.jobs.write_text(owner_line, encoding="utf-8")
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")
        request = SimpleNamespace(route_file=self.route_file, jobs=self.jobs)
        snapshots = []
        with mock.patch.object(T, "_historical_request", return_value=request), \
             mock.patch.object(T, "_completion_request", return_value=request), \
             mock.patch.object(T, "_commit_state_path", return_value=self.root / "missing-commit.json"), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.side_effect = (
                lambda _route, **kwargs: (
                    snapshots.append(kwargs["registry_snapshot"])
                    or {"execute": {"passed": True}}))
            registry.reset_metrics()
            with registry.registry_read_scope():
                selected_view = registry.registry_view(self.jobs)
                selected = selected_view.select_rows(attempt_id="att-a")
                with self.jobs.open("a", encoding="utf-8") as stream:
                    stream.write("job\topen\t/repo\t/wt\tother\t"
                                 "attempt_id=att-prereq,attempt_schema_version=2\n")
                state = T.owner_completion_state(
                    self.jobs, "done", self._metadata(attempt_id="att-a"),
                    selected_registry_rows=selected)
                self.assertEqual(state.state, "pending")
                self.assertIs(snapshots[-1].view, selected_view)
                self.assertEqual(snapshots[-1].lines, selected_view.lines)
                self.assertFalse(any("att-prereq" in line for line in snapshots[-1].lines))
            # The next judgement reads the registry as it is by then.
            pinned = snapshots[-1]
            T.owner_completion_state(self.jobs, "done", self._metadata(attempt_id="att-a"))
            fresh = registry.registry_snapshot(self.jobs)
            self.assertNotEqual(snapshots[-1].signature, pinned.signature)
            self.assertEqual(snapshots[-1].signature, fresh.signature)
            self.assertTrue(any("att-prereq" in line for line in snapshots[-1].lines))

    def test_incomplete_or_unreadable_registry_cannot_prove_no_commit_gate(self):
        request = SimpleNamespace(route_file=self.route_file, jobs=self.jobs)
        self.route_file.write_text(json.dumps(self.route), encoding="utf-8")
        with mock.patch.object(T, "_historical_request", return_value=request), \
             mock.patch.object(T, "_completion_request", return_value=request), \
             mock.patch.object(T, "_commit_state_path", return_value=self.root / "missing-commit.json"), \
             patch_split(T, "_route_module") as route_module:
            for raw in (b"malformed\n", b"job\tdone\t/repo\t/wt\towner\tpartial",
                        b"job\tdone\t/repo\t/wt\towner\tvalue=\xff\n"):
                with self.subTest(raw=raw):
                    self.jobs.write_bytes(raw)
                    state = T.owner_completion_state(
                        self.jobs, "done", self._metadata())
                    self.assertEqual(state.state, "unknown")
            self.jobs.unlink()
            state = T.owner_completion_state(self.jobs, "done", self._metadata())
            self.assertEqual(state.state, "unknown")
            route_module.return_value.terminal_gate_observation.assert_not_called()


class CompletionRequestDeferredGuardTest(unittest.TestCase):
    """C10 (S3a): `_completion_request`'s atomic pass check via `verdict_pass`."""

    def test_pending_deferred_owner_is_rejected_by_the_guard(self):
        metadata = {
            "workflow_completion": "runtime-v1", "worker_type": "owner",
            "dispatch_depth": "1", "attempt_id": "att-owner-deferred",
            "note": "completion-deferred", "failure_class": "infrastructure",
            "classifier_source": "registered-wrapper-completion-transient-v1",
        }
        self.assertIsNone(T._completion_request(Path("/nonexistent/jobs.log"), "done", metadata))

    def test_completed_deferred_owner_passes_the_guard(self):
        # The guard is the only thing under test -- once past it, prove that
        # by asserting the next real step (route resolution) was reached,
        # instead of building the rest of the owner/route plumbing here.
        metadata = {
            "workflow_completion": "runtime-v1", "worker_type": "owner",
            "dispatch_depth": "1", "attempt_id": "att-owner-deferred",
            "note": "completed-marker", "failure_class": "infrastructure",
            "classifier_source": "registered-wrapper-completion-transient-v1",
            "completion_marker": "/artifacts/.runtime/completions/one-shot.json",
        }
        with mock.patch.object(
            owner_route_binding, "resolve_owner_route_lifecycle",
            side_effect=RuntimeError("reached-past-the-guard"),
        ):
            with self.assertRaises(RuntimeError):
                T._completion_request(Path("/nonexistent/jobs.log"), "done", metadata)


class ProveRouteChildrenDeferredTest(unittest.TestCase):
    """C9 (S3a): a marker-bound deferred child node row satisfies terminal proof."""

    def _request(self, jobs):
        return T.TerminalCommitRequest(Path("/route.json"), "att-owner", jobs, Path("/root"))

    def _child_row(self, jobs, route_id, node_id, attempt_id, metadata_extra):
        meta = {
            "attempt_id": attempt_id, "route_id": route_id, "route_node": node_id,
        }
        meta.update(metadata_extra)
        pipe = ",".join(f"{k}={v}" for k, v in meta.items())
        jobs.write_text(f"2026-09-24T00:00:00Z\tdone\t/w\t/w\t{node_id}\t{pipe}\n", encoding="utf-8")

    def test_completed_deferred_child_satisfies_terminal_proof(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            route_hash = "sha256:" + "e" * 64
            route = {"route_id": "rt-children-deferred", "route_hash": route_hash,
                     "nodes": [{"id": "execute", "terminal": True}]}
            self._child_row(jobs, route["route_id"], "execute", "att-execute-deferred", {
                "route_hash": route_hash,
                "attempt_schema_version": "2", "dispatch_depth": "2", "transport": "headless",
                "execution_surface": "registered-headless", "registered_worker": "1",
                "fallback_hop": "same-harness-headless", "parent_attempt_id": "att-owner",
                "note": "completed-marker", "failure_class": "infrastructure",
                "classifier_source": "registered-wrapper-completion-transient-v1",
                "completion_marker": "/artifacts/.runtime/completions/execute.json",
                "launch_outcome": "reaped-before-publish",
            })
            # Canonicalized to the real exact-terminal gate shape (plan §3
            # Step 4.1): the terminal node loop now trusts `gate["passed"]`
            # instead of reimplementing a route_id/route_node scan.
            gates = {"execute": {"passed": True, "current": True,
                                 "attempt_id": "att-execute-deferred",
                                 "attempt_readiness": "quiescent"}}
            proof = T._prove_route_children(self._request(jobs), route, gates)
        self.assertEqual(proof.status, "proved")

    def test_pending_deferred_child_is_not_terminal_pass(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            route_hash = "sha256:" + "e" * 64
            route = {"route_id": "rt-children-pending", "route_hash": route_hash,
                     "nodes": [{"id": "execute", "terminal": True}]}
            self._child_row(jobs, route["route_id"], "execute", "att-execute-pending", {
                "route_hash": route_hash,
                "attempt_schema_version": "2", "dispatch_depth": "2", "transport": "headless",
                "execution_surface": "registered-headless", "registered_worker": "1",
                "fallback_hop": "same-harness-headless", "parent_attempt_id": "att-owner",
                "note": "completion-deferred", "failure_class": "infrastructure",
                "classifier_source": "registered-wrapper-completion-transient-v1",
                "launch_outcome": "reaped-before-publish",
            })
            # The pending gate shape is derived from readiness itself, not
            # invented, so the fixture cannot silently drift from the real
            # exact-terminal gate contract.
            marker = {"attempt_id": "att-execute-pending", "registered_worker": True}
            readiness = T.dispatch_contract.completion_attempt_readiness(
                route, route["nodes"][0], marker, jobs)
            self.assertEqual((readiness.state, readiness.reason),
                             ("unverifiable", "marker-attempt-not-terminal"))
            gates = {"execute": {"passed": False, "reason": readiness.reason,
                                 "attempt_id": "att-execute-pending"}}
            proof = T._prove_route_children(self._request(jobs), route, gates)
        self.assertEqual(proof.status, "rejected")
        self.assertEqual(proof.detail, "terminal-attempt-not-pass")


class OwnerTerminalPlacementReplayTest(unittest.TestCase):
    """A loose owner report stays where it was written and keeps one terminal identity."""

    NATIVE = {
        "claude": lambda text: [{"type": "result", "subtype": "success", "is_error": False, "result": text}],
        "codex": lambda text: [{"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                               {"type": "turn.completed"}],
        "opencode": lambda text: [{"type": "text", "sessionID": "ses_test", "part": {"type": "text", "text": text}},
                                  {"type": "step_finish", "sessionID": "ses_test",
                                   "part": {"type": "step-finish", "reason": "stop"}}],
    }

    def _settled(self, harness, rel):
        terminal = T
        from dispatch_completion_join import exact_attempt_row
        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        route, path, jobs, owner, cycle, review, request = fixture._prepare_fixture(harness, "autopilot-spec")
        report = fixture.write_output(cycle, rel=rel, data=b"verified transaction report\n")
        text = f"artifact: {report}\nverdict: PASS\nblocker: none"
        log = jobs.parent / "owner.jsonl"
        log.write_text("\n".join(json.dumps(r) for r in self.NATIVE[harness](text)) + "\n")
        jobs.write_text(jobs.read_text().replace(
            "worker_type=owner", f"attempt_schema_version=2,worker_type=owner,log_file={log},workflow_completion=runtime-v1"))
        fixture._closed_owner(jobs, owner)
        meta = exact_attempt_row(jobs, owner).metadata
        return fixture, terminal, route, path, jobs, owner, report, meta

    def test_first_finalize_refusal_reaches_inspect_and_late_completion_notice(self):
        import dispatch_supervision as supervision
        from dispatch_completion_join import exact_attempt_row

        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        route, route_file, jobs, owner, cycle, _artifact, request = fixture._prepare_fixture("codex")
        # Use an ordinary payload directory so structural runtime exclusion
        # does not mask the invalid-locator refusal on current main.
        evidence = Path(cycle["cycle_dir"]) / "artifacts" / "evidence" / "results"
        evidence.mkdir(parents=True)
        bad = evidence / "bad|name.txt"
        bad.write_bytes(b"preserve invalid locator payload")

        log = jobs.parent / "owner.jsonl"
        text = f"artifact: {bad}\nverdict: PASS\nblocker: none"
        log.write_text(json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": text}}) + "\n" +
            json.dumps({"type": "turn.completed"}) + "\n", encoding="utf-8")
        jobs.write_text(jobs.read_text().replace("worker_type=owner",
            f"attempt_schema_version=2,worker_type=owner,log_file={log},workflow_completion=runtime-v1"))
        fixture._closed_owner(jobs, owner)
        meta = exact_attempt_row(jobs, owner).metadata
        before_bad = bad.read_bytes()

        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            refused = T.settle_terminal_commit(request)
            # The same files give the same refusal: it is the owner's (a person's) to fix.
            self.assertEqual((refused.result, refused.reason), ("needs-owner", "producer-finalize-failed"), refused)
            attempts = T._commit_state_path(request).parent / "attempts"
            records = [json.loads(path.read_text(encoding="utf-8")) for path in attempts.glob("*.json")]
            record = next(row for row in records if row.get("reason") == "producer-finalize-failed")
            self.assertIn("output-invalid: locator-invalid-component:artifacts/evidence/results/bad|name.txt",
                          record["detail"])
            diagnosis = T.inspect_owner_completion(jobs, "done", meta)
            self.assertNotEqual(diagnosis.get("checkpoint"), "file-count-limit", diagnosis)
            refusal = diagnosis.get("last_refusal")
            self.assertIsInstance(refusal, dict, diagnosis)
            self.assertEqual(refusal["reason"], "producer-finalize-failed")
            self.assertIn("output-invalid: locator-invalid-component:artifacts/evidence/results/bad|name.txt",
                          refusal["detail"])
            self.assertTrue(Path(refusal["record_path"]).is_file())
            self.assertEqual(Path(refusal["record_path"]), next(attempts.glob("*.json")))
            self.assertIn("Correct the reported locator", refusal["remediation"])

            notices = supervision.materialize(jobs, {owner}, reason="workflow-completion-pending")
            receipt = notices[0]["receipt"]
            receipt_digest = supervision.receipt_digest(receipt)
            notice = supervision.render_text(receipt)
            self.assertIn("output-invalid", notice)
            self.assertIn("artifacts/evidence/results/bad|name.txt", notice)
            self.assertIn(Path(refusal["record_path"]).name, notice)
            self.assertIn("Correct the reported locator", notice)
            self.assertIn("judges closure again", notice)
            self.assertNotIn("retries closure automatically", notice)
            self.assertEqual(supervision.receipt_digest(receipt), receipt_digest)
        self.assertEqual(bad.read_bytes(), before_bad)

    def _invalid_output_owner(self, extra_bad=0):
        from dispatch_completion_join import exact_attempt_row

        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        route, route_file, jobs, owner, cycle, _artifact, request = fixture._prepare_fixture("codex")
        evidence = Path(cycle["cycle_dir"]) / "artifacts" / "evidence" / "results"
        evidence.mkdir(parents=True)
        bad = evidence / "bad|name.txt"
        bad.write_bytes(b"preserve invalid locator payload")
        for index in range(extra_bad):
            (evidence / f"many|bad-{index:04d}-{'x' * 60}.txt").write_bytes(b"row\n")
        log = jobs.parent / "owner.jsonl"
        text = f"artifact: {bad}\nverdict: PASS\nblocker: none"
        log.write_text(json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": text}}) + "\n" +
            json.dumps({"type": "turn.completed"}) + "\n", encoding="utf-8")
        jobs.write_text(jobs.read_text().replace("worker_type=owner",
            f"attempt_schema_version=2,worker_type=owner,log_file={log},workflow_completion=runtime-v1"))
        fixture._closed_owner(jobs, owner)
        return fixture, jobs, request, bad, exact_attempt_row(jobs, owner).metadata

    def _controller_passes(self, jobs, request, meta, passes):
        """What the steward does each pass: settle only an owner whose completion is still pending."""
        import artifact_producer
        calls = []
        real = artifact_producer.finalize_exact_cycle

        def counted(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        with mock.patch.object(artifact_producer, "finalize_exact_cycle", side_effect=counted):
            for _ in range(passes):
                if T.owner_completion_pending(jobs, "done", meta):
                    T.settle_terminal_commit(request)
        return len(calls)

    def test_an_invalid_output_refusal_is_held_until_a_named_file_changes(self):
        # W3 (2026-11-03): rt-a19fd722eb999f4c's settlement was refused 3,721 times for one
        # file name, about every pass, each try reading the cycle and taking the root's lock.
        fixture, jobs, request, bad, meta = self._invalid_output_owner()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            self.assertEqual(self._controller_passes(jobs, request, meta, 3), 1)
            state = T.owner_completion_state(jobs, "done", meta)
            self.assertEqual((state.state, state.reason), ("blocked", "producer-finalize-refused"))
            refusal = T.inspect_owner_completion(jobs, "done", meta)["last_refusal"]
            self.assertEqual(refusal["count"], 1)
            self.assertIn("bad|name.txt", refusal["detail"])
            self.assertIn("Correct the reported locator", refusal["remediation"])
            bad.rename(bad.with_name("bad-name.txt"))     # a person fixes the name
            self.assertTrue(T.owner_completion_pending(jobs, "done", meta))
            self.assertEqual(self._controller_passes(jobs, request, meta, 1), 1)
            self.assertNotEqual(T.owner_completion_state(jobs, "done", meta).reason,
                                "producer-finalize-refused")

    def test_hundreds_of_invalid_names_keep_a_readable_held_refusal(self):
        # RV-ADMIT follow-up: 701 invalid names made a 78,762-byte record, which the refusal
        # reader skips (over 64 KiB), so the refusal was settled again every round.
        fixture, jobs, request, bad, meta = self._invalid_output_owner(extra_bad=700)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            self.assertEqual(self._controller_passes(jobs, request, meta, 3), 1)
            state = T.owner_completion_state(jobs, "done", meta)
            self.assertEqual((state.state, state.reason), ("blocked", "producer-finalize-refused"))
            refusal = T.inspect_owner_completion(jobs, "done", meta)["last_refusal"]
            self.assertLess(Path(refusal["record_path"]).stat().st_size, 64 * 1024)
            self.assertRegex(refusal["detail"], r";and [0-9]+ more$")
            named = [item.partition(":")[2] for item in refusal["detail"][len("output-invalid: "):].split(";")
                     if ":" in item]
            directory = bad.parents[3]   # the cycle folder the paths are relative to
            for rel in named:   # a person fixes the names the record shows
                path = directory / rel
                path.rename(path.with_name(path.name.replace("|", "-")))
            self.assertTrue(T.owner_completion_pending(jobs, "done", meta))
            self.assertEqual(self._controller_passes(jobs, request, meta, 2), 1)   # refused on the next ones, held again
            nxt = T.inspect_owner_completion(jobs, "done", meta)["last_refusal"]
            self.assertNotEqual(nxt["detail"], refusal["detail"])

    def test_a_refusal_that_can_change_is_still_settled_again_each_pass(self):
        import artifact_producer
        fixture, jobs, request, bad, meta = self._invalid_output_owner()
        bad.rename(bad.with_name("bad-name.txt"))
        busy = artifact_producer.ProducerError("cycle-finalize-blocked-live-review", "live lease")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}), \
                mock.patch.object(artifact_producer, "finalize_exact_cycle", side_effect=busy) as finalize:
            for _ in range(3):
                if T.owner_completion_pending(jobs, "done", meta):
                    T.settle_terminal_commit(request)
        self.assertEqual(finalize.call_count, 3)

    def test_a_replayed_settlement_after_a_checkpoint_completes_for_every_harness(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                fixture, terminal, route, path, jobs, owner, report, meta = self._settled(harness, "owner-report.md")
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
                    first = terminal.settle_owner_completion(jobs, "done", meta)
                    self.assertEqual(first.result, "completed", first)
                    self.assertTrue(report.exists(), "nothing moves the loose report")
                    request = terminal.TerminalCommitRequest(path, owner, jobs, fixture.root)
                    state_path = terminal._commit_state_path(request)
                    stored = json.loads(state_path.read_text())
                    envelope = json.loads((state_path.parent / "owner-envelope.json").read_text())
                    producer_binding = terminal.load_producer_binding(
                        artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding
                    cycle_record = artifact_producer.read_cycle_record(fixture.root, producer_binding["cycle_id"])
                    cycle_dir = artifact_producer.cycle_dir(fixture.root, cycle_record["campaign_id"],
                                                            producer_binding["cycle_id"], cycle_record)
                    official = cycle_dir / "artifacts/spec/prd.md"
                    self.assertEqual(envelope["primary_path"], str(official.resolve()))
                    self.assertEqual(first.shared_publication["status"], "admitted", first)
                    manifest = json.loads((cycle_dir / "manifest.json").read_text())
                    primary_rows = [row for row in manifest["artifacts"] if row.get("role") == "primary"]
                    self.assertEqual(len(primary_rows), 1)
                    primary_id = primary_rows[0]["artifact_id"]
                    primary_revision = next(row for row in manifest["artifact_revisions"]
                                            if row["artifact_id"] == primary_id)
                    self.assertEqual(primary_revision["locator"]["path"],
                                     "artifacts/spec/prd.md")
                    handoff = terminal.completed_owner_handoff(jobs, "done", meta)
                    self.assertIn(f"artifact: {official.resolve()}", handoff)
                    import work_start
                    consumed = work_start._outcome(jobs, owner)
                    self.assertIn("handoff", consumed)
                    self.assertIn(f"artifact: {official.resolve()}", consumed["handoff"])
                    self.assertEqual(consumed["shared_publication"]["shared_reference_revision_id"],
                                     first.shared_publication["shared_reference_revision_id"])
                    self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
                    second = terminal.settle_owner_completion(jobs, "done", meta)
                    self.assertEqual(second.result, "completed", second)
                    self.assertEqual(json.loads(state_path.read_text())["terminal_commit_id"], stored["terminal_commit_id"])
                    row = ROUTE.terminal_gate_observation(route, jobs=jobs, exact_terminal=True)["prd-transaction"]
                    self.assertTrue(row["passed"], row)
                    self.assertEqual(row["evidence"], str(report))  # identity stays the worker's own locator
                    self.assertEqual(row["evidence_digest"], ROUTE.evidence_digest(report))
                    self.assertFalse((ROUTE.completion_dir(route["route_id"], jobs=jobs) / "prd-transaction.json").exists())

    def test_settled_completion_does_not_depend_on_progress_ledger(self):
        import workflow_state
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                fixture, terminal, route, path, jobs, owner, report, meta = self._settled(harness, "owner-report.md")
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
                    request = terminal._completion_request(jobs, "done", meta)
                    # Seal the real outcome, cycle and envelope before the
                    # workflow controller has published its COMPLETE suffix.
                    self.assertEqual(terminal.settle_terminal_commit(request).result, "completed")
                    ledger = workflow_state.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs)
                    self.assertNotEqual(ledger.read_only_state()["workflow_state"], "COMPLETE")
                    before = ledger.journal()
                    self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
                    self.assertEqual(ledger.journal(), before)
                    self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")

    def test_settled_history_reuses_its_producer_proof_until_an_input_changes(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "owner-report.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            self.assertEqual(terminal.settle_owner_completion(jobs, "done", meta).result, "completed")
            artifact_producer._HISTORICAL_OBSERVATIONS.clear()
            artifact_producer._HISTORICAL_PROJECTIONS.clear()
            terminal._route_module.cache_clear()
            code_imports = []
            loader = importlib.util.spec_from_file_location
            def load_code(name, path, *args, **kwargs):
                if name == "terminal_capability_route":
                    code_imports.append(str(path))
                return loader(name, path, *args, **kwargs)
            verify = artifact_producer._verify_sealed_cycle_locked
            with patch_split(artifact_producer, "_verify_sealed_cycle_locked", wraps=verify) as checked, \
                 mock.patch.object(importlib.util, "spec_from_file_location", side_effect=load_code):
                self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
                first_count = checked.call_count
                self.assertGreater(first_count, 0)
                self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
                self.assertEqual(checked.call_count, first_count)
                index_path = artifact_admission._index_path(fixture.root)
                original = index_path.read_bytes()
                index_path.write_bytes(b"{}")
                self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "unknown")
                self.assertGreater(checked.call_count, first_count)
                index_path.write_bytes(original)
                self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
            self.assertEqual(len(code_imports), 1, "code reuse must not suppress fresh data rejection/recovery")

    def test_historical_observer_protects_corruption_missing_duty_and_unsettled_child(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "owner-report.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            self.assertEqual(terminal.settle_owner_completion(jobs, "done", meta).result, "completed")
            request = terminal.TerminalCommitRequest(path, owner, jobs, fixture.root)
            slot = terminal._commit_state_path(request).parent
            for target, damage in [(slot / "producer-binding.json", lambda raw: raw + b" "),
                    (slot / "owner-envelope.json", lambda raw: b"{}"),
                    (ROUTE.outcome_path(path), lambda raw: b"{}")]:
                raw = target.read_bytes()
                target.write_bytes(damage(raw))
                self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "unknown", str(target))
                target.write_bytes(raw)
                self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
            state_path = slot / "terminal-commit.json"
            original_state = state_path.read_bytes()
            state = json.loads(original_state)
            state["campaign_goal_duty"] = True
            state_path.write_text(json.dumps(state))
            self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).reason, "campaign-goal-close-pending")
            state_path.write_bytes(original_state)
            index_path = artifact_admission._index_path(fixture.root)
            index_bytes = index_path.read_bytes()
            index_path.unlink()
            with mock.patch.object(artifact_admission, "ensure_root_identity", side_effect=AssertionError("reader allocated identity")):
                self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "unknown")
            self.assertFalse(index_path.exists())
            index_path.write_bytes(index_bytes)
            rows = jobs.read_bytes()
            jobs.write_text(jobs.read_text().replace("\tdone\t", "\topen\t", 1))
            self.assertNotEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
            jobs.write_bytes(rows)
            leases = artifact_producer._review_lease_dir(fixture.root,
                json.loads((slot / "producer-binding.json").read_text())["cycle_id"])
            leases.mkdir(parents=True, exist_ok=True)
            (leases / "unverifiable.json").write_text("corrupt unknown lease")
            self.assertNotEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")

    def test_settled_work_whose_boot_is_no_longer_listed_stays_complete(self):
        # A row of an earlier release names only its boot, and the host's journal drops old boots:
        # measured again, that process reads `process-boot-unverifiable` for good.
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "owner-report.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            self.assertEqual(terminal.settle_owner_completion(jobs, "done", meta).result, "completed")
            claims, rows = {}, []
            for index, line in enumerate(jobs.read_text().splitlines(), 1):
                fields = line.split("\t")
                values = terminal.dispatch_contract.parse_registry_metadata(fields[5])
                values.update(pid=str(index), pid_start="1", pid_ns="pid:[1]", artifact_root=str(fixture.root))
                claims[str(index)] = {"claimant_identity": {
                    "pid": index, "starttime": "1", "pid_namespace": 1,
                    "boot_id": "10000094-0000-4000-8000-0000000000a3"}}
                rows.append((fields, values))
            jobs.write_text("".join("\t".join([*fields[:5], ",".join(f"{k}={v}" for k, v in values.items())]) + "\n"
                                    for fields, values in rows))
            governor = fixture.root / ".runtime/model-worker-governor/state.json"
            governor.parent.mkdir(parents=True, exist_ok=True)
            governor.write_text(json.dumps({"claims": claims}))
            for _fields, values in rows:
                measured = terminal.dispatch_contract.attempt_process_quiescence(values, terminal_receipt=True)
                self.assertEqual((measured.state, measured.reason), ("unverifiable", "process-boot-unverifiable"))
            from dispatch_completion_join import exact_attempt_row
            meta = exact_attempt_row(jobs, owner).metadata
            with terminal.dispatch_contract.quiescence_record_scope() as quiescence:
                state = terminal.owner_completion_state(jobs, "done", meta)
            self.assertEqual((state.state, state.reason), ("complete", ""))
            self.assertEqual(quiescence.observed, 0)
            self.assertIn("verdict: PASS", terminal.completed_owner_handoff(jobs, "done", meta))
            # The registry still decides: a related row that is open again is not finished work.
            settled = jobs.read_text()
            for row in settled.splitlines(keepends=True):
                with self.subTest(reopened=row.split("\t")[4]):
                    jobs.write_text(settled.replace(row, row.replace("\tdone\t", "\topen\t", 1)))
                    self.assertNotEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")

    def test_a_worker_result_its_parent_closed_and_sealed_first_settles_over_the_same_bytes(self):
        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        route, route_file, jobs, owner, cycle, _artifact, request = fixture._prepare_fixture()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            fixture._closed_owner(jobs, owner)
            closed, _created = ROUTE.close_route(route, route_file, None, "taken", jobs=jobs)
            self.assertIs(closed["terminal_gate_proven"], True)
            artifact_producer.finalize(fixture.root, cycle_id=cycle["cycle_id"], jobs=jobs)
            before = ROUTE.outcome_path(route_file).read_bytes()
            self.assertEqual(T.settle_terminal_commit(request).result, "completed")
            state = json.loads(T._commit_state_path(request).read_text())
            self.assertEqual(state["state"], "owner-envelope-sealed")
            self.assertIn("verdict: PASS", T._observe_settled_transaction(request, state)[0])
            self.assertEqual(T.settle_terminal_commit(request).result, "completed")
            self.assertEqual(ROUTE.outcome_path(route_file).read_bytes(), before)

    def test_historical_inline_owner_marker_keeps_original_digest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = root / "jobs.log"
            path = root / "route.json"
            route = {"route_id": "rt-inline", "route_hash": "sha256:" + "a" * 64,
                "nodes": [{"id": "sync", "terminal": True, "terminal_gate": "lab-sync"}]}
            marker = {"route_id": route["route_id"], "route_hash": route["route_hash"],
                "node_id": "sync", "attempt_id": "att-owner-sync-inline", "completion_gate": "lab-sync",
                "execution_surface": "inline", "registered_worker": False,
                "evidence": {"sha256": "b" * 64, "path": str(root / "cleaned-report")}}
            raw = json.dumps(marker).encode()
            (root / "sync.json").write_bytes(raw)
            request = T.TerminalCommitRequest(path, "att-owner", jobs, root)
            module = mock.Mock()
            module.owner_executed_terminal.return_value = True
            module.completion_dir.return_value = root
            module.outcome_path.return_value = root / "missing-outcome"
            gates = T._settled_gate_rows(module, route, request, {"sync": {}}, historical=True)
            self.assertEqual(gates["sync"]["marker_digest"], T.hashlib.sha256(raw).hexdigest())
            self.assertEqual(gates["sync"]["attempt_id"], "att-owner-sync-inline")
            self.assertEqual(gates["sync"]["evidence_digest"], "b" * 64)
            self.assertEqual((root / "sync.json").read_bytes(), raw)

    def test_settled_worker_row_keeps_the_evidence_digest_its_closed_outcome_recorded(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = root / "jobs.log"
            path = root / "route.json"
            route = {"route_id": "rt-report-edit", "route_hash": "sha256:" + "a" * 64,
                "nodes": [{"id": "report", "terminal": True, "terminal_gate": "code-report"}]}
            marker = {"route_id": route["route_id"], "route_hash": route["route_hash"],
                "node_id": "report", "attempt_id": "att-report", "completion_gate": "code-report",
                "evidence": {"sha256": "b" * 64, "path": str(root / "final_report.md")}}
            raw = json.dumps(marker).encode()
            (root / "report.json").write_bytes(raw)
            recorded = {"passed": True, "current": True, "node_id": "report", "attempt_id": "att-report",
                "completion_gate": "code-report", "marker_digest": T.hashlib.sha256(raw).hexdigest(),
                "evidence_digest": "c" * 64, "evidence": str(root / "final_report.md")}
            outcome = root / "outcome.json"
            module = mock.Mock()
            module.owner_executed_terminal.return_value = False
            module.completion_dir.return_value = root
            module.outcome_path.return_value = outcome
            request = T.TerminalCommitRequest(path, "att-owner", jobs, root)
            cases = (
                ("edited-after-marker", recorded, "c" * 64),
                ("other-marker-bytes", {**recorded, "marker_digest": "d" * 64}, "b" * 64),
                ("other-attempt", {**recorded, "attempt_id": "att-other"}, "b" * 64),
            )
            for name, row, expected in cases:
                with self.subTest(name):
                    outcome.write_text(json.dumps({"route_id": route["route_id"], "route_hash": route["route_hash"],
                        "terminal_gate_proven": True, "terminal_gates": {"report": row}}))
                    for historical in (False, True):
                        gates = T._settled_gate_rows(module, route, request, {"report": {}}, historical=historical)
                        self.assertEqual(gates["report"]["evidence_digest"], expected)
                        self.assertEqual(gates["report"]["marker_digest"], T.hashlib.sha256(raw).hexdigest())
            outcome.unlink()
            gates = T._settled_gate_rows(module, route, request, {"report": {}})
            self.assertEqual(gates["report"]["evidence_digest"], "b" * 64)

    def test_historical_root_alias_cleaned_cwd_and_no_transitive_writes(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "owner-report.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            self.assertEqual(terminal.settle_owner_completion(jobs, "done", meta).result, "completed")
            binding_path = terminal.producer_binding_path(fixture.root, route["route_id"], owner)
            raw = binding_path.read_bytes()
            old_root = fixture.root
            moved = old_root.with_name("moved-root")
            old_root.rename(moved)
            old_root.symlink_to(moved, target_is_directory=True)
            report.unlink()
            before = {str(p.relative_to(moved)): p.read_bytes() for p in moved.rglob("*") if p.is_file()}
            with mock.patch.object(artifact_admission, "_acquire_lock", side_effect=AssertionError("reader took lock")), \
                 patch_split(artifact_producer, "refresh_cycle", side_effect=AssertionError("reader refreshed")):
                observed = terminal.owner_completion_state(jobs, "done", meta)
                self.assertEqual(observed.state, "complete", observed)
                self.assertIn("verdict: PASS", terminal.completed_owner_handoff(jobs, "done", meta))
            self.assertEqual(binding_path.read_bytes(), raw)
            self.assertEqual(before, {str(p.relative_to(moved)): p.read_bytes() for p in moved.rglob("*") if p.is_file()})
            request = terminal.TerminalCommitRequest(path, owner, jobs, moved)
            state = json.loads(terminal._commit_state_path(request).read_text())
            self.assertNotEqual(terminal._reverify_forward_recovery(request, state).status, "proved")
            slot = terminal._commit_state_path(request).parent
            goal = slot / "campaign-goal.json"
            goal.write_text(json.dumps({"status": "pending", "terminal_commit_id": state["terminal_commit_id"]}))
            self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).reason, "campaign-goal-close-pending")
            goal.unlink()
            envelope = slot / "owner-envelope.txt"
            envelope.write_text("corrupt")
            self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "unknown")
            self.assertIsNone(terminal.completed_owner_handoff(jobs, "done", meta))

    def test_a_report_already_in_its_bucket_is_unchanged(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "spec/_internal/owner-report.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            self.assertEqual(terminal.settle_owner_completion(jobs, "done", meta).result, "completed")
            self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
            self.assertEqual(terminal.settle_owner_completion(jobs, "done", meta).result, "completed")

    def test_explicit_owner_handoff_primary_precedes_exact_owner_log_artifact(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "owner-report.md")
        producer_binding = terminal.load_producer_binding(
            artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding
        cycle_record = artifact_producer.read_cycle_record(fixture.root, producer_binding["cycle_id"])
        cycle_dir = artifact_producer.cycle_dir(fixture.root, cycle_record["campaign_id"],
                                                producer_binding["cycle_id"], cycle_record)
        chosen = cycle_dir / "artifacts" / "plans" / "z-user-report.md"
        chosen.parent.mkdir(parents=True, exist_ok=True)
        chosen.write_bytes(b"explicit owner handoff\n")
        meta = {**meta, "owner_handoff": {"primary": str(chosen)}}
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            result = terminal.settle_owner_completion(jobs, "done", meta)
            self.assertEqual(result.result, "completed", result)
            request = terminal._completion_request(jobs, "done", meta)
            envelope = json.loads((terminal._commit_state_path(request).parent / "owner-envelope.json").read_text())
        self.assertNotEqual(report.resolve(), chosen.resolve())
        self.assertEqual(envelope["primary_path"], str(chosen.resolve()))

    def test_private_cycle_hint_is_ignored_during_real_producer_settlement(self):
        fixture, terminal, route, path, jobs, owner, owner_report, meta = self._settled("claude", "owner-report.md")
        producer_binding = terminal.load_producer_binding(
            artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner)
        original_primary = str(owner_report.resolve())
        terminal._atomic_json(producer_binding.path, {**producer_binding.binding, "primary": original_primary})
        cycle_record = artifact_producer.read_cycle_record(fixture.root, producer_binding.binding["cycle_id"])
        cycle_dir = artifact_producer.cycle_dir(fixture.root, cycle_record["campaign_id"],
                                                producer_binding.binding["cycle_id"], cycle_record)
        private = cycle_dir / ".cycle.json"
        self.assertTrue(private.is_file())
        meta = {**meta, "owner_handoff": {"primary": str(private)}}
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            result = terminal.settle_owner_completion(jobs, "done", meta)
            self.assertEqual(result.result, "completed", result)
            request = terminal._completion_request(jobs, "done", meta)
            envelope = json.loads((terminal._commit_state_path(request).parent / "owner-envelope.json").read_text())
            binding = terminal.load_producer_binding(
                artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding
        self.assertEqual(binding.get("primary"), original_primary)
        envelope_primary = Path(envelope["primary_path"]).resolve()
        self.assertTrue(envelope_primary.is_relative_to((cycle_dir / "artifacts").resolve()),
                        f"envelope={envelope_primary} artifacts={cycle_dir / 'artifacts'}")
        manifest = json.loads((cycle_dir / "manifest.json").read_text())
        primary_rows = [row for row in manifest["artifacts"] if row.get("role") == "primary"]
        self.assertEqual(len(primary_rows), 1)
        primary_id = primary_rows[0]["artifact_id"]
        revision = next(row for row in manifest["artifact_revisions"] if row["artifact_id"] == primary_id)
        self.assertEqual(revision["locator"]["path"],
                         "artifacts/" + envelope_primary.relative_to(cycle_dir / "artifacts").as_posix())
        self.assertNotEqual(envelope["primary_path"], str(private.resolve()))

    def test_existing_exact_claim_without_local_state_replays_bound_primary(self):
        fixture, terminal, route, path, jobs, owner, original, meta = self._settled("claude", "owner-report.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            request = terminal._completion_request(jobs, "done", meta)
            interrupted = terminal.settle_terminal_commit(
                request, terminal.TerminalCommitServices(crash_after="claim-after"))
            self.assertEqual(interrupted.result, "recoverable")
            selected = terminal.load_producer_binding(
                artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding["primary"]
            claim = terminal.dispatch_contract.terminal_claim_observation(jobs, route["route_id"], owner)
            self.assertIsNotNone(claim)
            state_path = terminal._commit_state_path(request)
            state_path.unlink()
            # Resolve the cycle from the exact producer binding; the later hint
            # is a distinct, otherwise-valid payload artifact.
            binding = terminal.load_producer_binding(
                artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding
            cycle_record = artifact_producer.read_cycle_record(fixture.root, binding["cycle_id"])
            cycle_dir = artifact_producer.cycle_dir(
                fixture.root, cycle_record["campaign_id"], binding["cycle_id"], cycle_record)
            alternate = cycle_dir / "artifacts" / "alternate-owner-report.md"
            alternate.parent.mkdir(parents=True, exist_ok=True)
            alternate.write_text("later valid alternative\n")
            self.assertEqual(terminal._valid_cycle_primary(
                str(alternate), root=fixture.root, binding=binding), alternate.resolve())
            late_request = terminal.TerminalCommitRequest(
                path, owner, jobs, fixture.root, {"primary": str(alternate)})
            replay = terminal.settle_terminal_commit(late_request)
            self.assertEqual(replay.result, "completed", replay)
            envelope = json.loads((state_path.parent / "owner-envelope.json").read_text())
            binding_after = terminal.load_producer_binding(
                artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding
        self.assertEqual(binding_after["primary"], selected)
        self.assertEqual(Path(envelope["primary_path"]).name, Path(selected).name)
        self.assertNotEqual(envelope["primary_path"], str(alternate.resolve()))
        self.assertNotEqual(original.resolve(), alternate.resolve())

    def test_primary_binding_survives_crash_after_claim_and_exact_replay(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "owner-report.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            request = terminal._completion_request(jobs, "done", meta)
            interrupted = terminal.settle_terminal_commit(
                request, terminal.TerminalCommitServices(crash_after="claim-after"))
            self.assertEqual((interrupted.result, interrupted.reason), ("recoverable", "recovery-unavailable"))
            binding = terminal.load_producer_binding(
                artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding
            official = Path(report).parent / "spec/prd.md"
            self.assertEqual(binding["primary"], str(official.resolve()))
            replay = terminal.settle_terminal_commit(request)
            self.assertEqual(replay.result, "completed", replay)
            handoff = terminal.completed_owner_handoff(jobs, "done", meta)
            # Admission also creates a shared PRD; the claimed cycle primary
            # above remains the owner handoff's representative on replay.
            placed = official
        self.assertIn(f"artifact: {placed.resolve()}", handoff)

    def test_a_changed_or_missing_report_is_history_after_settlement(self):
        for harness in ("claude",):   # the damage is to the report file, whatever shape the native result had
            for damage in ("bytes", "missing"):
                with self.subTest(harness=harness, damage=damage):
                    fixture, terminal, route, path, jobs, owner, report, meta = self._settled(harness, "owner-report.md")
                    with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
                        self.assertEqual(terminal.settle_owner_completion(jobs, "done", meta).result, "completed")
                        if damage == "bytes":
                            report.write_text("tampered after settlement")
                        else:
                            report.unlink()
                        self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
                        replay = terminal.settle_owner_completion(jobs, "done", meta)
                        self.assertEqual(replay.result, "completed", replay)

    def test_finalize_and_admission_crash_replay_keep_one_primary_envelope_and_revision(self):
        for checkpoint in ("finalize-after", "admission-after"):
            with self.subTest(checkpoint=checkpoint):
                fixture, terminal, route, path, jobs, owner, report, meta = self._settled("codex", "spec/REPORT.md")
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
                    request = terminal._completion_request(jobs, "done", meta)
                    first = terminal.settle_terminal_commit(request, terminal.TerminalCommitServices(crash_after=checkpoint))
                    self.assertEqual(first.result, "recoverable", first)
                    outcome = ROUTE.outcome_path(path).read_bytes()
                    state = json.loads(terminal._commit_state_path(request).read_text())
                    commit_id = state["terminal_commit_id"]
                    binding = terminal.load_producer_binding(
                        artifact_root=fixture.root, route_id=route["route_id"], owner_attempt_id=owner).binding
                    cycle = artifact_producer.read_cycle_record(fixture.root, binding["cycle_id"])
                    directory = artifact_producer.cycle_dir(fixture.root, cycle["campaign_id"], cycle["cycle_id"], cycle)
                    manifest = (directory / "manifest.json").read_bytes()
                    source = {p: p.read_bytes() for p in (directory / "artifacts").rglob("*") if p.is_file()}
                    recovered = terminal.settle_owner_completion(jobs, "done", meta)
                    self.assertEqual(recovered.result, "completed", recovered)
                    self.assertEqual(recovered.shared_publication["status"], "admitted", recovered)
                    envelope_path = terminal._commit_state_path(request).parent / "owner-envelope.txt"
                    envelope = envelope_path.read_bytes()
                    retry = terminal.settle_owner_completion(jobs, "done", meta)
                    self.assertEqual(retry.shared_publication["shared_reference_revision_id"],
                                     recovered.shared_publication["shared_reference_revision_id"])
                    self.assertEqual(artifact_producer.list_references(fixture.root, "spec")[0]["revisions"],
                                     [recovered.shared_publication["shared_reference_revision_id"]])
                    self.assertEqual(json.loads(terminal._commit_state_path(request).read_text())["terminal_commit_id"], commit_id)
                    self.assertEqual(ROUTE.outcome_path(path).read_bytes(), outcome)
                    self.assertEqual((directory / "manifest.json").read_bytes(), manifest)
                    self.assertEqual(envelope_path.read_bytes(), envelope)
                    self.assertEqual(source, {p: p.read_bytes() for p in source})

    def test_admission_failure_is_visible_without_reopening_pass_or_overwriting_primary(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("opencode", "spec/REPORT.md")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            with patch_split(artifact_producer, "admit_shared",
                                   side_effect=artifact_producer.ProducerError("shared-spec-conflict", "policy")):
                completed = terminal.settle_owner_completion(jobs, "done", meta)
            self.assertEqual(completed.result, "completed", completed)
            self.assertEqual(completed.shared_publication["status"], "pending")
            request = terminal._completion_request(jobs, "done", meta)
            outcome = ROUTE.outcome_path(path).read_bytes()
            envelope = (terminal._commit_state_path(request).parent / "owner-envelope.txt").read_bytes()
            # Publication is not a terminal gate: the completion is whole, and the
            # sealed summary carries the publication that did not happen.
            self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
            import work_intent
            self.assertIn("shared-spec-conflict", work_intent.sealed_summary(meta, owner))
            diagnosis = terminal.inspect_owner_completion(jobs, "done", meta)
            self.assertEqual(diagnosis["state"], "completed")
            self.assertEqual(diagnosis["shared_publication"]["status"], "pending")
            self.assertIn("--attempt", diagnosis["recovery_command"])
            import workflow_state
            self.assertEqual(workflow_state.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs).state()["workflow_state"], "COMPLETE")
            recovered = terminal.settle_owner_completion(jobs, "done", meta)
            self.assertEqual(recovered.shared_publication["status"], "admitted", recovered)
            self.assertEqual(terminal.owner_completion_state(jobs, "done", meta).state, "complete")
            self.assertEqual(ROUTE.outcome_path(path).read_bytes(), outcome)
            self.assertEqual((terminal._commit_state_path(request).parent / "owner-envelope.txt").read_bytes(), envelope)

    def test_missing_official_prd_keeps_report_fallback_and_publication_pending_without_synthesis(self):
        fixture, terminal, route, path, jobs, owner, report, meta = self._settled("claude", "spec/REPORT.md")
        (report.parent / "prd.md").unlink()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs), "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            completed = terminal.settle_owner_completion(jobs, "done", meta)
            self.assertEqual(completed.result, "completed", completed)
            self.assertEqual(completed.shared_publication["reason"], "official-spec-prd-missing")
            self.assertIn(f"artifact: {report}", completed.envelope_text)
            self.assertFalse((report.parent / "prd.md").exists())
            self.assertEqual(artifact_producer.list_references(fixture.root, "spec"), [])


class RootReportSealTerminalTest(unittest.TestCase):
    """A report left directly under the cycle folder is adopted by the seal and completes to the end."""

    def _owner(self, *, collision=False):
        from dispatch_completion_join import exact_attempt_row
        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        route, route_file, jobs, owner, cycle, report, request = fixture._prepare_quick_root_report("claude")
        cycle_dir = Path(cycle["cycle_dir"])
        self.assertEqual(report, cycle_dir / "report.md")
        if collision:
            (cycle_dir / "artifacts" / "report.md").write_bytes(b"an earlier copy\n")
        log = jobs.parent / "owner.jsonl"
        text = f"artifact: {report}\nverdict: PASS\nblocker: none"
        log.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                   "result": text}) + "\n")
        jobs.write_text(jobs.read_text().replace(
            "worker_type=owner", f"attempt_schema_version=2,worker_type=owner,log_file={log},workflow_completion=runtime-v1"))
        fixture._closed_owner(jobs, owner)
        meta = exact_attempt_row(jobs, owner).metadata
        return fixture, route, route_file, jobs, owner, cycle_dir, report, request, meta

    def test_a_root_report_with_pass_seals_and_the_completion_names_the_new_path(self):
        fixture, route, route_file, jobs, owner, cycle_dir, report, request, meta = self._owner()
        moved = cycle_dir / "artifacts" / "report.md"
        body = report.read_bytes()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            first = T.settle_owner_completion(jobs, "done", meta)
            self.assertEqual(first.result, "completed", first)
            self.assertFalse(report.exists())
            self.assertEqual(moved.read_bytes(), body)
            slot = T._commit_state_path(request).parent
            envelope = json.loads((slot / "owner-envelope.json").read_text())
            self.assertEqual(envelope["primary_path"], str(moved.resolve()))
            self.assertIn(f"artifact: {moved.resolve()}", T.completed_owner_handoff(jobs, "done", meta))
            summary = (slot / "completion-summary.md").read_text(encoding="utf-8")
            self.assertIn(str(moved.resolve()), summary)
            self.assertEqual(T.owner_completion_state(jobs, "done", meta).state, "complete")
            record = artifact_producer.read_cycle_record(
                fixture.root, json.loads((cycle_dir / ".cycle.json").read_text())["cycle_id"])
            self.assertEqual([row["from"] for row in record["root_report_moves"]], ["report.md"])
            # The gate still names the worker's own path; reading it follows the move.
            row = ROUTE.terminal_gate_observation(route, jobs=jobs, exact_terminal=True)["one-shot"]
            self.assertTrue(row["passed"], row)
            self.assertEqual(row["evidence"], str(report))
            self.assertEqual(row["evidence_digest"], ROUTE.evidence_digest(report))
            self.assertEqual(ROUTE.evidence_digest(report), ROUTE.evidence_digest(moved))
            # A retry after the seal delivers the same completion.
            second = T.settle_owner_completion(jobs, "done", meta)
            self.assertEqual(second.result, "completed", second)
            self.assertEqual(json.loads((slot / "owner-envelope.json").read_text()), envelope)

    def test_a_colliding_root_report_is_a_held_refusal_that_a_person_can_clear(self):
        fixture, route, route_file, jobs, owner, cycle_dir, report, request, meta = self._owner(collision=True)
        earlier = cycle_dir / "artifacts" / "report.md"
        calls = []
        real = artifact_producer.finalize_exact_cycle

        def counted(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}), \
                mock.patch.object(artifact_producer, "finalize_exact_cycle", side_effect=counted):
            for _ in range(3):
                if T.owner_completion_pending(jobs, "done", meta):
                    T.settle_terminal_commit(request)
            self.assertEqual(len(calls), 1, "the same refusal is held, not retried by every pass")
            state = T.owner_completion_state(jobs, "done", meta)
            self.assertEqual((state.state, state.reason), ("blocked", "producer-finalize-refused"))
            refusal = T.inspect_owner_completion(jobs, "done", meta)["last_refusal"]
            self.assertIn("root-report-target-exists:report.md", refusal["detail"])
            self.assertIn("root-report-target-exists:artifacts/report.md", refusal["detail"])
            self.assertEqual((report.read_bytes(), earlier.read_bytes()),
                             (b"verified fixture report\n", b"an earlier copy\n"))
            earlier.unlink()   # a person removes the overlapping copy
            self.assertTrue(T.owner_completion_pending(jobs, "done", meta))
            self.assertEqual(T.settle_terminal_commit(request).result, "completed")
            self.assertEqual(len(calls), 2)
            self.assertEqual(earlier.read_bytes(), b"verified fixture report\n")


class CodeRouteSpecPublicationIntegrationTest(unittest.TestCase):
    def _fixture(self):
        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def _git_worktree(self, fixture):
        worktree = Path(fixture._tmp.name) / "code-source"
        worktree.mkdir()
        subprocess.run(["git", "init", "-q", str(worktree)], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.email", "fixture@example.com"], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.name", "Fixture"], check=True)
        (worktree / "README.md").write_text("fixture source\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(worktree), "commit", "-qm", "fixture source"], check=True)
        return worktree

    def _owner_metadata(self, fixture, jobs, owner, report):
        from dispatch_completion_join import exact_attempt_row
        owner_log = jobs.parent / "code-owner.jsonl"
        text = f"artifact: {report}\nverdict: PASS\nblocker: none"
        owner_log.write_text(json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": text}}) + "\n" +
                             json.dumps({"type": "turn.completed"}) + "\n", encoding="utf-8")
        jobs.write_text(jobs.read_text().replace(
            "worker_type=owner", f"attempt_schema_version=2,worker_type=owner,log_file={owner_log},workflow_completion=runtime-v1"))
        fixture._closed_owner(jobs, owner)
        return exact_attempt_row(jobs, owner).metadata

    def test_standard_code_transaction_cli_publishes_component_prd_during_terminal_settlement(self):
        fixture = self._fixture()
        fixture.activate()

        # Establish a real shared base through the existing spec publication path.
        base_route, base_file, base_cycle = fixture.begin("direct", "autopilot-spec", "update")
        base_prd = fixture.write_output(base_cycle, rel="spec/c/prd.md", data=b"# Component\nBefore\n")
        fixture.close(base_route, base_file)
        artifact_producer.finalize(fixture.root, cycle_id=base_cycle["cycle_id"])
        base_publication = artifact_producer.completed_spec_publication(
            fixture.root, cycle_id=base_cycle["cycle_id"], settle=True)
        self.assertEqual(base_publication["status"], "admitted", base_publication)

        # The source worktree and route are isolated from the invoking owner.
        worktree = self._git_worktree(fixture)

        route, route_file, jobs, owner, cycle, report, _request = fixture._prepare_fixture(
            "claude", "autopilot-code", worktree=worktree)
        persisted = json.loads(route_file.read_text(encoding="utf-8"))
        execute = next(node for node in persisted["nodes"] if node["id"] == "execute")
        self.assertEqual(Path(persisted["cwd"]).resolve(), worktree.resolve())
        self.assertEqual(Path(persisted["artifact_root"]).resolve(), fixture.root.resolve())
        self.assertTrue(persisted["spec_touch"])
        self.assertIn("spec/**", execute["write_scope"])

        edit = (
            "import os; from pathlib import Path; "
            "p=Path(os.environ['AGENT_SPEC_ROOT'])/'prd.md'; "
            "p.write_bytes(p.read_bytes()+b'After\\n')"
        )
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_ARTIFACT_", "AGENT_ROUTE_", "AGENT_REVIEW_",
                                      "AGENT_DISPATCH_", "AGENT_OWNER_"))}
        env.update({"AGENT_ARTIFACT_ROOT": str(fixture.root),
                    "AGENT_ROUTE_FILE": str(route_file),
                    "AGENT_ROUTE_ID": route["route_id"],
                    "AGENT_ROUTE_NODE": "execute"})
        transaction = Path(__file__).resolve().parents[1] / "utilities/spec-transaction.py"
        command = [sys.executable, str(transaction), "run",
                   "--artifact-root", str(fixture.root),
                   "--worktree", str(worktree),
                   "--route", str(route_file),
                   "--node", "execute",
                   "--spec-root", "c",
                   "--", sys.executable, "-c", edit]
        result = subprocess.run(command, cwd=worktree, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        cycle_dir = Path(cycle["cycle_dir"])
        cycle_prd = cycle_dir / "artifacts/spec/c/prd.md"
        source_bytes = cycle_prd.read_bytes()
        self.assertEqual(source_bytes, b"# Component\nBefore\nAfter\n")
        self.assertEqual((cycle_dir / "artifacts/spec/c/_internal/versions/v1/prd.md").read_bytes(),
                         base_prd.read_bytes())

        metadata = self._owner_metadata(fixture, jobs, owner, report)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            settled = T.settle_owner_completion(jobs, "done", metadata)
        self.assertEqual(settled.result, "completed", settled)
        self.assertEqual(settled.shared_publication["status"], "admitted", settled)
        self.assertEqual(artifact_producer.read_cycle_record(fixture.root, cycle["cycle_id"])["state"], "sealed")

        revision_id = settled.shared_publication["shared_reference_revision_id"]
        reference_id = settled.shared_publication["shared_reference_id"]
        shared_tree, revision = artifact_producer._verified_shared_spec(fixture.root, reference_id, revision_id)
        self.assertEqual(shared_tree["c/prd.md"], source_bytes)
        self.assertEqual(shared_tree["c/_internal/versions/v1/prd.md"], base_prd.read_bytes())
        self.assertEqual(revision["spec_merge"]["base_revision_id"],
                         base_publication["shared_reference_revision_id"])
        reference = artifact_producer._read_json(
            artifact_producer._reference_path(fixture.root, "spec", reference_id))
        self.assertEqual(reference["revisions"], [base_publication["shared_reference_revision_id"], revision_id])

    def _whole_tree_code_cycle(self, harness="claude"):
        """A code cycle whose spec transaction ran on the bucket top (whole-tree seed)
        and added a component, as rt-13e7f2fe8bdea383 did; returns the settled pieces."""
        fixture = self._fixture()
        fixture.activate()
        base_route, base_file, base_cycle = fixture.begin("direct", "autopilot-spec", "update")
        fixture.write_output(base_cycle, rel="spec/prd.md", data=b"# Root\nBefore\n")
        fixture.write_output(base_cycle, rel="spec/c/prd.md", data=b"# Component\nKept\n")
        fixture.close(base_route, base_file)
        artifact_producer.finalize(fixture.root, cycle_id=base_cycle["cycle_id"])
        base = artifact_producer.completed_spec_publication(
            fixture.root, cycle_id=base_cycle["cycle_id"], settle=True)
        self.assertEqual(base["status"], "admitted", base)
        worktree = self._git_worktree(fixture)
        route, route_file, jobs, owner, cycle, report, _request = fixture._prepare_fixture(
            harness, "autopilot-code", worktree=worktree)
        edit = ("import os; from pathlib import Path; s=Path(os.environ['AGENT_SPEC_ROOT']); "
                "p=s/'prd.md'; p.write_bytes(p.read_bytes()+b'After\\n'); "
                "(s/'peer').mkdir(); (s/'peer'/'prd.md').write_bytes(b'# Peer\\nR1\\n')")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_ARTIFACT_", "AGENT_ROUTE_", "AGENT_REVIEW_",
                                      "AGENT_DISPATCH_", "AGENT_OWNER_"))}
        env.update({"AGENT_ARTIFACT_ROOT": str(fixture.root), "AGENT_ROUTE_FILE": str(route_file),
                    "AGENT_ROUTE_ID": route["route_id"], "AGENT_ROUTE_NODE": "execute"})
        transaction = Path(__file__).resolve().parents[1] / "utilities/spec-transaction.py"
        done = subprocess.run([sys.executable, str(transaction), "run", "--artifact-root", str(fixture.root),
                               "--worktree", str(worktree), "--route", str(route_file), "--node", "execute",
                               "--", sys.executable, "-c", edit],
                              cwd=worktree, env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        spec = Path(cycle["cycle_dir"]) / "artifacts/spec"
        receipt = json.loads((spec / artifact_producer.SPEC_BASE_RECEIPT).read_text())
        # The production shape: complete, whole-tree, no per-component states.
        self.assertIs(receipt["seed_complete"], True)
        self.assertNotIn("components", receipt)
        self.assertNotIn("component_seeds", receipt)
        metadata = self._owner_metadata(fixture, jobs, owner, report)
        return fixture, jobs, owner, metadata, spec

    def test_whole_tree_seeded_code_cycle_publishes_and_closes(self):
        fixture, jobs, owner, metadata, spec = self._whole_tree_code_cycle()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}):
            settled = T.settle_owner_completion(jobs, "done", metadata)
            self.assertEqual(settled.result, "completed", settled)
            self.assertEqual(settled.shared_publication["status"], "admitted", settled)
            self.assertEqual(T.owner_completion_state(jobs, "done", metadata).state, "complete")
        tree, _ = artifact_producer._verified_shared_spec(
            fixture.root, settled.shared_publication["shared_reference_id"],
            settled.shared_publication["shared_reference_revision_id"])
        self.assertEqual(tree["peer/prd.md"], (spec / "peer/prd.md").read_bytes())
        self.assertEqual(tree["prd.md"], b"# Root\nBefore\nAfter\n")
        self.assertEqual(tree["c/prd.md"], b"# Component\nKept\n")

    def test_unpublishable_spec_completes_once_and_names_the_publication_for_every_owner_harness(self):
        import dispatch_completion_join as JOIN
        import dispatch_supervision
        import work_intent
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                fixture, jobs, owner, metadata, spec = self._whole_tree_code_cycle(harness)
                prd = (spec / "peer/prd.md").read_bytes()
                with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                                  "AGENT_ARTIFACT_ROOT": str(fixture.root)}), \
                        mock.patch.object(T, "_parent_has_notice_carrier", return_value=True), \
                        mock.patch.object(dispatch_supervision, "materialize") as notice, \
                        patch_split(artifact_producer, "admit_shared", side_effect=artifact_producer.ProducerError(
                            "shared-spec-conflict", "prd.md same-unit-changed")):
                    settled = T.settle_owner_completion(jobs, "done", metadata)
                    self.assertEqual(settled.result, "completed", settled)
                    self.assertEqual((settled.shared_publication["status"], settled.shared_publication["reason"]),
                                     ("pending", "shared-spec-conflict"))
                    # The route closes and the completion is deliverable: no pending closure notice.
                    notice.assert_not_called()
                    self.assertEqual(T.owner_completion_state(jobs, "done", metadata).state, "complete")
                summary = work_intent.sealed_summary(metadata, owner)
                self.assertIn("shared-spec-conflict", summary)
                self.assertEqual(sum("shared-spec-conflict" in line for line in summary.splitlines()), 1)
                followup = JOIN.completion_followup_text(
                    {"children": [{"attempt_id": owner, "required_action": "advance-completed"}]}, jobs=str(jobs))
                self.assertIn(summary, followup)
                # The registered PRD stays in the cycle; nothing was published or removed.
                self.assertEqual((spec / "peer/prd.md").read_bytes(), prd)
                self.assertEqual(len(artifact_producer.list_references(fixture.root, "spec")[0]["revisions"]), 1)

    def test_standard_code_terminal_without_spec_transaction_remains_completed_noop(self):
        fixture = self._fixture()
        worktree = self._git_worktree(fixture)
        route, _route_file, jobs, owner, _cycle, report, _request = fixture._prepare_fixture(
            "claude", "autopilot-code", worktree=worktree)
        metadata = self._owner_metadata(fixture, jobs, owner, report)
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs),
                                          "AGENT_ARTIFACT_ROOT": str(fixture.root)}), \
                patch_split(artifact_producer, "list_references",
                                  side_effect=AssertionError("unseeded code must not enumerate references")), \
                patch_split(artifact_producer, "admit_shared",
                                  side_effect=AssertionError("unseeded code must not attempt publication")):
            settled = T.settle_owner_completion(jobs, "done", metadata)
        self.assertEqual(settled.result, "completed", settled)
        self.assertIsNone(settled.shared_publication)
        self.assertEqual(T.owner_completion_state(jobs, "done", metadata).state, "complete")
        self.assertEqual(route["capability"], "autopilot-code")


class ReviewedWorktreeSettlementTest(unittest.TestCase):
    """One settlement of an owner whose source review is bound to its worktree: the tree is read in full
    once, and a change made before the claim is still seen at the claim."""

    def setUp(self):
        import review_source_subject
        from dispatch_completion_join import exact_attempt_row
        self.subject = review_source_subject
        fixture = self.fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.activate()
        module, producer = PRODUCER_FIXTURE.R, PRODUCER_FIXTURE.P
        self.worktree = Path(fixture._tmp.name) / "reviewed-source"
        self.worktree.mkdir()
        for args in (("init", "-q"), ("config", "user.email", "fixture@example.com"), ("config", "user.name", "Fixture")):
            subprocess.run(["git", "-C", str(self.worktree), *args], check=True)
        (self.worktree / "engine.py").write_text("value = 'reviewed'\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.worktree), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.worktree), "commit", "-qm", "reviewed source"], check=True)
        nested = PRODUCER_FIXTURE.nested("claude", "codex")
        nested["checked_worktree"] = str(self.worktree)
        self.route = module.compose_route(
            capability="autopilot-code", capability_mode="dev", shape="solo", graph=None, slug="reviewed-settlement",
            cwd=self.worktree, artifact_root=fixture.root, intensity="standard", signals=["shared-contract"],
            frameless=True, unassigned=True, registered_headless_evidence=PRODUCER_FIXTURE.registered_headless(),
            dispatch_evidence={"tuples": [nested]})
        route_file = Path(PRODUCER_FIXTURE.L.admit_runtime_route(fixture.root, self.route).route_file)
        self.jobs, self.owner = Path(fixture._tmp.name) / "jobs.log", "att-reviewed-owner"
        environment = mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(self.jobs),
                                                   "AGENT_ARTIFACT_ROOT": str(fixture.root)})
        environment.start()
        self.addCleanup(environment.stop)

        def row(slug, metadata):
            return (f"2026-09-08T00:00:00Z\topen\t{self.worktree}\t{self.worktree}\t{slug}\t"
                    + ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n")

        identity = {"route_id": self.route["route_id"], "route_hash": self.route["route_hash"]}
        log = self.jobs.parent / "owner.jsonl"
        owner_row = row("owner", {
            "attempt_schema_version": "2", "attempt_id": self.owner, "worker_type": "owner", "unit": "_kernel/owner",
            "dispatch_depth": "1", "registered_worker": "1", "harness": "claude", "log_file": log,
            "workflow_completion": "runtime-v1", "owner_route_file": route_file,
            **{f"owner_{key}": value for key, value in identity.items()}})
        self.jobs.write_text(owner_row)
        cycle = producer.begin(fixture.root, route_file=route_file, capability="autopilot-code",
                               intensity="standard", jobs=self.jobs, owner_attempt_id=self.owner)
        review = next(node for node in self.route["nodes"] if node["id"] == "impl-review")
        verdict = fixture.write_output(cycle, rel="_internal/dev_reviews/review.md", data=b"reviewed; no findings\n")
        report = fixture.write_output(cycle, rel="plans/fixture/final_report.md", data=b"verified fixture report\n")
        attempt = "att-source-review"
        self.jobs.write_text(owner_row + row("impl-review", {
            "attempt_schema_version": "2", "attempt_id": attempt, "parent_attempt_id": self.owner,
            "worker_type": "review", "unit": review["unit"], "dispatch_depth": "2", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "harness": "codex", **identity, "route_node": review["id"],
            "failure_class": "pass", "launch_outcome": "reaped-before-publish",
            **review_source_subject.seal_attempt(self.jobs, self.route, review, attempt)}))
        module.complete_node(self.route, review, review["id"], verdict, attempt_id=attempt, jobs=self.jobs)
        text = f"artifact: {report}\nverdict: PASS\nblocker: none"
        log.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text}) + "\n")
        fixture._closed_owner(self.jobs, self.owner)
        self.meta = exact_attempt_row(self.jobs, self.owner).metadata

    def settle(self, at_claim=lambda: None, at_proof=lambda: None, entry=None):
        """One settlement as the runtime runs it. ``at_claim`` runs once the first registry lock of the
        terminal claim is held, ``at_proof`` as the proof inside that lock starts. Returns the full reads."""
        from dispatch_completion_join import materialize_after_terminal_close
        entry = entry or (lambda: materialize_after_terminal_close(self.jobs, self.owner))
        read, lock, prove = self.subject._read_regular, T._jobs_lock, T.prove_terminal_authority
        reads, claims, locked = [], [], []

        @contextlib.contextmanager
        def claim_lock(jobs):
            with lock(jobs) as held:
                if not claims:
                    claims.append(1)
                    at_claim()
                locked.append(1)
                try:
                    yield held
                finally:
                    locked.pop()

        def proof(request):
            if locked:
                at_proof()
            return prove(request)

        def counted(path):
            if path == self.worktree / "engine.py":
                reads.append(path)
            return read(path)

        with mock.patch.object(self.subject, "_read_regular", side_effect=counted), \
                patch_split(T, "_jobs_lock", side_effect=claim_lock), \
                mock.patch.object(T, "prove_terminal_authority", side_effect=proof):
            entry()
        self.claims = len(claims)
        return len(reads)

    def state(self):
        return T.owner_completion_state(self.jobs, "done", self.meta).state

    def test_one_settlement_reads_the_reviewed_worktree_in_full_once(self):
        reads = self.settle()
        self.assertEqual((self.state(), self.claims, reads), ("complete", 1, 1))

    def test_a_delivery_recovery_reads_the_reviewed_worktree_in_full_once(self):
        from dispatch_completion_join import ensure_completion_record
        made = []
        reads = self.settle(entry=lambda: made.append(ensure_completion_record(self.jobs, self.owner, {}, now=0.0)))
        self.assertEqual((made[0].reason, self.state(), reads), ("created", "complete", 1))

    def test_the_finish_command_reads_the_reviewed_worktree_in_full_once(self):
        import io
        import runpy
        command = [T.__file__, "finish", "--jobs", str(self.jobs), "--attempt", self.owner]
        printed, read, reads = io.StringIO(), self.subject._read_regular, []

        def counted(path):
            reads.append(path.name)
            return read(path)

        with mock.patch.object(sys, "argv", command), contextlib.redirect_stdout(printed), \
                mock.patch.object(self.subject, "_read_regular", side_effect=counted), \
                self.assertRaises(SystemExit) as ended:
            runpy.run_path(T.__file__, run_name="__main__")
        self.assertEqual((ended.exception.code, json.loads(printed.getvalue())["result"]), (0, "completed"))
        self.assertEqual((self.state(), reads.count("engine.py")), ("complete", 1))

    def test_a_file_changed_before_the_claim_is_seen_by_the_proof_inside_the_lock(self):
        engine = self.worktree / "engine.py"
        edit = (lambda: engine.write_text("value = 'edited'\n", encoding="utf-8"),
                lambda: engine.write_text("value = 'reviewed'\n", encoding="utf-8"))
        add = (lambda: (self.worktree / "late.py").write_text("late = 1\n", encoding="utf-8"),
               lambda: (self.worktree / "late.py").unlink())
        for moment in ("at_claim", "at_proof"):
            for change, undo in (edit, add):
                with self.subTest(moment=moment, change=change):
                    reads = self.settle(**{moment: change})
                    self.assertEqual((self.state(), self.claims), ("pending", 1))
                    self.assertIsNone(T.dispatch_contract.terminal_claim_observation(
                        self.jobs, self.route["route_id"], self.owner), "a changed source is never claimed")
                    self.assertEqual(reads, 2, "the changed tree is read in full again")
                undo()
        self.settle()
        self.assertEqual(self.state(), "complete")

    def test_a_marker_the_resource_reconcile_changed_is_seen_before_the_claim(self):
        from dispatch_resource_wait import supervisor
        marker = ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs) / "impl-review.json"
        saved = marker.read_bytes()
        with mock.patch.object(supervisor(), "reconcile_resource_artifacts",
                               side_effect=lambda *args, **kwargs: marker.unlink()):
            self.settle()
        self.assertEqual((self.state(), self.claims), ("pending", 0))
        marker.write_bytes(saved)
        self.settle()
        self.assertEqual(self.state(), "complete")

    def test_one_settlement_holds_a_passing_gate_until_the_claim_and_never_a_refusal(self):
        marker = ROUTE.completion_dir(self.route["route_id"], jobs=self.jobs) / "impl-review.json"
        saved = marker.read_bytes()

        def passed():
            return ROUTE.terminal_gate_observation(self.route, jobs=self.jobs, exact_terminal=True)["one-shot"]["passed"]

        with T.settlement_reads():
            marker.unlink()
            self.assertFalse(passed())
            marker.write_bytes(saved)
            self.assertTrue(passed())
            marker.unlink()
            self.assertTrue(passed())
            self.subject.confirm_sources_again()
            self.assertFalse(passed())
        marker.write_bytes(saved)
        self.assertTrue(passed())

    def test_every_look_outside_a_settlement_reads_the_worktree_anew(self):
        review = next(node for node in self.route["nodes"] if node["id"] == "impl-review")
        with mock.patch.object(self.subject, "_read_regular", wraps=self.subject._read_regular) as read:
            for looks in (1, 2):
                self.subject.observe(self.route, review)
                self.assertEqual(sum(call.args[0].name == "engine.py" for call in read.call_args_list), looks)


class OwnerFinishPrimaryRegressionTest(_TerminalCommitFixture):
    def test_request_carries_optional_owner_handoff_primary(self):
        request = self.request()
        self.assertTrue(hasattr(request, "owner_handoff"))
        self.assertIsNone(request.owner_handoff)

    def test_explicit_owner_primary_wins_envelope_fallback_for_nonproducer_route(self):
        owner_report = self.root / "z-user-report.md"
        owner_report.write_text("owner report\n")
        request = T.TerminalCommitRequest(self.route_file, "att-a3fixture", self.jobs,
                                          self.root, {"primary": str(owner_report)})
        services, _ = self.services()
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            result = T.settle_terminal_commit(request, services)
        self.assertEqual(result.result, "completed", (result.reason, result.detail))
        envelope = json.loads((T._commit_state_path(request).parent / "owner-envelope.json").read_text())
        self.assertEqual(envelope["primary_path"], str(owner_report.resolve()))

    def test_outside_owner_hint_is_ignored_and_existing_terminal_fallback_remains(self):
        foreign = self.root.parent / "foreign-owner-report.md"
        foreign.write_text("outside root\n")
        request = T.TerminalCommitRequest(self.route_file, "att-a3fixture", self.jobs,
                                          self.root, {"primary": str(foreign)})
        services, _ = self.services()
        with mock.patch.object(T, "prove_terminal_authority", return_value=T.TerminalProof("proved", gates=self.gates)), \
             mock.patch.object(T, "producer_lifecycle_applies", return_value=False), \
             patch_split(T, "_route_module") as route_module:
            route_module.return_value.terminal_gate_observation.return_value = self.gates
            result = T.settle_terminal_commit(request, services)
        self.assertEqual(result.result, "completed", (result.reason, result.detail))
        envelope = json.loads((T._commit_state_path(request).parent / "owner-envelope.json").read_text())
        self.assertEqual(envelope["primary_path"], str(self.artifact.resolve()))



class ProducerFinalizeRefusalHoldTest(PRODUCER_FIXTURE.ProducerTestBase):
    """The held-refusal evidence path on real producer cycles: only a
    deterministic refusal whose recorded lineage is unchanged still holds."""

    def setUp(self):
        super().setUp()
        self.P = PRODUCER_FIXTURE.P
        self.R = PRODUCER_FIXTURE.R
        lineage = PRODUCER_FIXTURE.RouteLineageBindingTest
        for name in ("_root_route", "_publish_root", "_continuation", "_begin", "_close"):
            setattr(self, name, getattr(lineage, name).__get__(self))
        self.activate()
        self.owner = "att-refusal-owner"
        self.detail = "cycle-route-binding-mismatch:lineage-fork: rt-a:rt-b,rt-c"

    def _published_cycle(self, slug):
        route = self._root_route(slug)
        self._publish_root(route)
        started = self._begin(route)
        self.write_output(started, "plans/hold/plan.md")
        self._close(route)
        return route, started, self.P.read_cycle_record(self.root, started["cycle_id"])

    def _request(self, route):
        return T.TerminalCommitRequest(
            self.R.canonical_route_path(self.root, route["route_id"]),
            self.owner, self.jobs, self.root)

    def _publish_binding(self, route, record):
        binding = {
            "schema_version": 1, "contract": T.CONTRACT,
            "owner_attempt_id": self.owner,
            "route_file": str(self.R.canonical_route_path(self.root, route["route_id"])),
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "artifact_root": str(self.root),
            "root_identity": {"repository_id": PRODUCER_FIXTURE.REPO_ID,
                              "artifact_root_id": PRODUCER_FIXTURE.ROOT_ID},
            "campaign_id": record["campaign_id"], "cycle_id": record["cycle_id"],
            "producer_id": record["producer_id"],
            "cycle_record_digest": T.cycle_identity_digest(record),
            "observed_state": record["state"],
        }
        T._atomic_json(T.producer_binding_path(self.root, route["route_id"], self.owner),
                       binding, exclusive=True)
        return binding

    def _checkpoint(self, request, state="route-closed"):
        # A checkpoint the notice reader accepts as this exact owner's: the
        # route identity and the binding digest the commit id is derived from.
        route = json.loads(Path(request.route_file).read_text(encoding="utf-8"))
        binding_path = T.producer_binding_path(self.root, route["route_id"], self.owner)
        producer_digest = T._digest(binding_path.read_bytes())
        marker_digest = "a" * 64
        T._atomic_json(T._commit_state_path(request), {
            "schema_version": 1, "state": state, "owner_attempt_id": self.owner,
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "terminal_marker_digest": marker_digest,
            "producer_binding_digest": producer_digest,
            "terminal_commit_id": T.terminal_commit_id(
                route_id=route["route_id"], route_hash=route["route_hash"],
                owner_attempt_id=self.owner, marker_digest=marker_digest,
                producer_digest=producer_digest),
        }, exclusive=True)

    def _metadata(self):
        return {"workflow_completion": "runtime-v1", "worker_type": "owner",
                "dispatch_depth": "1", "attempt_id": self.owner, "failure_class": "pass"}

    def _state(self, request):
        with mock.patch.object(T, "_historical_request", return_value=request):
            return T._owner_completion_state_scoped(self.jobs, "done", self._metadata())

    def _attempt_file(self, request, reason, detail):
        import hashlib
        event = hashlib.sha256(f"{reason}:{detail}".encode()).hexdigest()
        return T._commit_state_path(request).parent / "attempts" / f"{event}.json"

    def _handoff_cycle(self, slug):
        begin = self._root_route(slug)
        self._publish_root(begin)
        started = self._begin(begin)
        unused = [self._continuation(begin, reason=f"never-run-resume-{index}")
                  for index in (1, 2)]
        successor = self._continuation(begin, reason="owner-pin-handoff")
        record = self.P.read_cycle_record(self.root, started["cycle_id"])
        return begin, unused, successor, started, record

    @contextlib.contextmanager
    def _handoff(self, source, successor):
        import route_parent_close

        def handoff(route, *, jobs=None):
            return {"successor": successor} if route["route_id"] == source["route_id"] else None

        with mock.patch.object(route_parent_close, "verified_owner_pin_handoff_close",
                               side_effect=handoff):
            yield

    def _join_row(self, metadata):
        from dispatch_completion_join import ChildRow
        raw = "\t".join(["2026-10-31T00:00:00Z", "done", str(self.root), str(self.root), "owner",
                         ",".join(f"{key}={value}" for key, value in metadata.items())])
        return ChildRow(order=0, status="done", slug="owner", attempt_id=self.owner,
                        raw=raw, metadata=metadata)

    def _write_owner_row(self, **extra):
        metadata = {**self._metadata(), "attempt_schema_version": "2",
                    "launch_outcome": "reaped-before-publish", **extra}
        self.jobs.write_text("\t".join([
            "2026-10-31T00:00:00Z", "done", str(self.root), str(self.root), "owner",
            ",".join(f"{key}={value}" for key, value in metadata.items()),
        ]) + "\n", encoding="utf-8")
        return metadata

    def test_matching_recorded_evidence_holds_and_is_read_back(self):
        route, started, record = self._published_cycle("refusal-hold-match")
        request = self._request(route)
        self._publish_binding(route, record)
        evidence = T._finalize_refusal_evidence(self.root, record)
        self.assertIsNotNone(evidence)
        self.assertTrue(evidence.startswith("sha256:"))
        T._record_attempt(request, "producer-finalize-failed", self.detail, evidence)
        self.assertEqual(T.last_owner_refusal(request)["evidence"], evidence)
        self.assertTrue(T._finalize_refusal_held(request, "route-closed"))

    def test_a_missing_binding_does_not_hold(self):
        route, started, record = self._published_cycle("refusal-hold-missing")
        request = self._request(route)
        evidence = T._finalize_refusal_evidence(self.root, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail, evidence)
        self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

    def test_changed_lineage_does_not_hold(self):
        route, started, record = self._published_cycle("refusal-hold-changed")
        request = self._request(route)
        self._publish_binding(route, record)
        evidence = T._finalize_refusal_evidence(self.root, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail, evidence)
        self.assertTrue(T._finalize_refusal_held(request, "route-closed"))
        # A later continuation changes the cycle's lineage: the old judgment
        # is no longer what the next settle would see.
        self._continuation(route, reason="late-branch")
        self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

    def test_a_recorded_but_different_digest_does_not_hold(self):
        route, started, record = self._published_cycle("refusal-hold-other")
        request = self._request(route)
        self._publish_binding(route, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail,
                          "sha256:" + "0" * 64)
        self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

    def test_an_old_record_without_evidence_does_not_hold(self):
        route, started, record = self._published_cycle("refusal-hold-old")
        request = self._request(route)
        self._publish_binding(route, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail)
        T._record_attempt(request, "producer-finalize-failed", self.detail)
        refusal = T.last_owner_refusal(request)
        self.assertIsNone(refusal["evidence"])
        self.assertEqual(refusal["count"], 2)
        self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

    def test_a_foreign_evidence_value_is_ignored(self):
        route, started, record = self._published_cycle("refusal-hold-foreign")
        request = self._request(route)
        self._publish_binding(route, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail)
        path = self._attempt_file(request, "producer-finalize-failed", self.detail)
        value = json.loads(path.read_text(encoding="utf-8"))
        value["evidence"] = "not-a-digest"
        path.write_text(json.dumps(value), encoding="utf-8")
        self.assertIsNone(T.last_owner_refusal(request)["evidence"])
        self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

    def test_transient_causes_are_not_held_even_with_matching_evidence(self):
        route, started, record = self._published_cycle("refusal-hold-transient")
        request = self._request(route)
        self._publish_binding(route, record)
        evidence = T._finalize_refusal_evidence(self.root, record)
        for detail in ("output-invalid: locator-invalid-component:artifacts/a|b",
                       "route-unreadable: /root/.runtime/routes/rt-a.json",
                       "route-lineage-unverified: cycle:rt-a"):
            with self.subTest(detail=detail):
                T._record_attempt(request, "producer-finalize-failed", detail, evidence)
                self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

    def test_owner_completion_state_blocks_only_while_the_evidence_holds(self):
        route, started, record = self._published_cycle("refusal-hold-state")
        request = self._request(route)
        self._publish_binding(route, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail,
                          T._finalize_refusal_evidence(self.root, record))
        self._checkpoint(request)
        state = self._state(request)
        self.assertEqual((state.state, state.reason),
                         ("blocked", "producer-finalize-refused"))
        # Old refusal records stay pending: the fixed code judges them again.
        old_route, old_started, old_record = self._published_cycle("refusal-hold-state-old")
        old_request = self._request(old_route)
        self._publish_binding(old_route, old_record)
        T._record_attempt(old_request, "producer-finalize-failed", self.detail)
        self._checkpoint(old_request)
        old_state = self._state(old_request)
        self.assertEqual((old_state.state, old_state.reason), ("pending", "route-closed"))

    def test_completion_route_hash_mismatch_is_a_held_refusal(self):
        route, started, record = self._published_cycle("refusal-hold-hash")
        request = self._request(route)
        self._publish_binding(route, record)
        T._record_attempt(request, "producer-finalize-failed",
                          f"completion-route-hash-mismatch: {route['route_id']}",
                          T._finalize_refusal_evidence(self.root, record))
        self.assertTrue(T._finalize_refusal_held(request, "route-closed"))

    def test_a_changed_binding_hash_is_refused_then_held(self):
        route, started, record = self._published_cycle("refusal-hold-binding-hash")
        request = self._request(route)
        binding = self._publish_binding(route, record)
        wrong = dict(binding, route_hash="sha256:" + "0" * 64)
        with self.assertRaises(self.P.ProducerError) as caught:
            self.P.finalize_exact_cycle(self.root, cycle_id=record["cycle_id"],
                                        expected_binding=wrong)
        self.assertEqual(caught.exception.code, "completion-route-hash-mismatch")
        # The terminal controller wraps this as producer-finalize-failed; the
        # recorded detail is the same typed refusal, and the unchanged lineage
        # still holds it.
        T._record_attempt(request, "producer-finalize-failed", str(caught.exception),
                          T._finalize_refusal_evidence(self.root, record))
        self.assertTrue(T._finalize_refusal_held(request, "route-closed"))

    def test_finish_rejudges_despite_a_held_refusal(self):
        route, started, record = self._published_cycle("refusal-hold-finish")
        request = self._request(route)
        binding = self._publish_binding(route, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail,
                          T._finalize_refusal_evidence(self.root, record))
        self.assertTrue(T._finalize_refusal_held(request, "route-closed"))
        sealed = self.P.finalize_exact_cycle(self.root, cycle_id=record["cycle_id"],
                                             expected_binding=binding)
        self.assertEqual(sealed["status"], "sealed")

    def test_a_changed_judgment_runtime_clears_the_hold(self):
        route, started, record = self._published_cycle("refusal-hold-runtime")
        request = self._request(route)
        self._publish_binding(route, record)
        T._record_attempt(request, "producer-finalize-failed", self.detail,
                          T._finalize_refusal_evidence(self.root, record))
        self.assertTrue(T._finalize_refusal_held(request, "route-closed"))
        with mock.patch.object(T, "_judgment_runtime", return_value="release:next"):
            self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

    def test_an_old_record_does_not_block_the_fixed_finalize(self):
        import hashlib
        import route_parent_close
        begin = self._root_route("refusal-old-record")
        self._publish_root(begin)
        started = self._begin(begin)
        unused = [self._continuation(begin, reason=f"old-record-unused-{index}")
                  for index in (1, 2)]
        successor = self._continuation(begin, reason="old-record-handoff")
        record = self.P.read_cycle_record(self.root, started["cycle_id"])
        self.write_output(started, "plans/old/plan.md")
        self._close(successor)
        binding = self._publish_binding(successor, record)
        request = self._request(successor)
        T._record_attempt(request, "producer-finalize-failed", self.detail)
        T._record_attempt(request, "producer-finalize-failed", self.detail)
        attempt_path = self._attempt_file(request, "producer-finalize-failed", self.detail)
        before = json.loads(attempt_path.read_text(encoding="utf-8"))
        self.assertEqual(before["count"], 2)
        self._checkpoint(request)
        self.assertEqual(self._state(request).state, "pending")

        def handoff(route, *, jobs=None):
            return {"successor": successor} if route["route_id"] == begin["route_id"] else None

        with mock.patch.object(route_parent_close, "verified_owner_pin_handoff_close",
                               side_effect=handoff):
            sealed = self.P.finalize_exact_cycle(self.root, cycle_id=record["cycle_id"],
                                                 expected_binding=binding)
        self.assertEqual(sealed["status"], "sealed")
        self.assertEqual(sorted(row["route_id"] for row in sealed["skipped_continuations"]),
                         sorted(route["route_id"] for route in unused))
        stored = self.P.read_cycle_record(self.root, record["cycle_id"])
        self.assertEqual(stored["skipped_continuations"], sealed["skipped_continuations"])
        after = json.loads(attempt_path.read_text(encoding="utf-8"))
        self.assertEqual((after["count"], after["first_ns"]), (2, before["first_ns"]))

    def _record_superseded_refusal(self, begin, record):
        """The review's repro: a PASS owner binding points at the non-leaf begin route."""
        binding = self._publish_binding(begin, record)
        request = self._request(begin)
        with self.assertRaises(self.P.ProducerError) as caught:
            self.P.finalize_exact_cycle(self.root, cycle_id=record["cycle_id"],
                                        expected_binding=binding)
        self.assertEqual(caught.exception.code, "cycle-route-binding-mismatch:superseded-route")
        T._record_attempt(request, "producer-finalize-failed", str(caught.exception),
                          T._finalize_refusal_evidence(self.root, record))
        self._checkpoint(request)
        return binding, request

    def test_a_successor_seal_releases_the_non_leaf_binding_hold(self):
        begin, unused, successor, started, record = self._handoff_cycle(
            "refusal-hold-successor-seal")
        self.write_output(started, "plans/hold/plan.md")
        self._close(successor)
        _binding, request = self._record_superseded_refusal(begin, record)
        self.assertEqual((self._state(request).state, self._state(request).reason),
                         ("blocked", "producer-finalize-refused"))
        # Another route (the verified handoff successor) seals the same cycle:
        # the recorded refusal no longer describes what the next settle sees.
        successor_binding = self._publish_binding(successor, record)
        with self._handoff(begin, successor):
            sealed = self.P.finalize_exact_cycle(self.root, cycle_id=record["cycle_id"],
                                                 expected_binding=successor_binding)
        self.assertEqual(sealed["status"], "sealed")
        self.assertEqual(self._state(request).state, "pending")
        # A pending route-closed state is settled again, not held.
        from dispatch_completion_join import _join_snapshot
        metadata = self._write_owner_row()
        row = self._join_row(metadata)
        settlement_calls = []

        def settlement(child_row, _previous=None):
            settlement_calls.append(child_row.attempt_id)
            return {"attempt_id": child_row.attempt_id, "closed": False,
                    "reason": "producer-finalize-pending"}

        with mock.patch.object(T, "_historical_request", return_value=request):
            _join_snapshot(
                jobs=self.jobs, initial=[row], refresh=lambda _attempts: [row],
                identity={"parent_attempt_id": self.owner},
                interval=0.01, timeout=0.0, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=None, settlement=settlement,
            )
        self.assertEqual(settlement_calls, [self.owner])
        # unused is still the never-run branch this seal passed over.
        self.assertEqual(sorted(item["route_id"] for item in sealed["skipped_continuations"]),
                         sorted(route["route_id"] for route in unused))

    def test_a_damaged_begin_route_is_refused_held_and_released_on_restore(self):
        route, started, record = self._published_cycle("refusal-hold-damaged-begin")
        request = self._request(route)
        binding = self._publish_binding(route, record)
        route_file = self.R.canonical_route_path(self.root, route["route_id"])
        original = route_file.read_bytes()
        damaged = json.loads(original)
        damaged["slug"] = damaged["slug"] + "-damaged"
        route_file.write_text(json.dumps(damaged), encoding="utf-8")
        with self.assertRaises(self.P.ProducerError) as caught:
            self.P.finalize_exact_cycle(self.root, cycle_id=record["cycle_id"],
                                        expected_binding=binding)
        self.assertEqual(caught.exception.code, "route-invalid")
        # The begin route cannot be read as the recorded route, yet its own
        # (size, mtime_ns) still gives the refusal durable evidence.
        evidence = T._finalize_refusal_evidence(self.root, record)
        self.assertIsNotNone(evidence)
        T._record_attempt(request, "producer-finalize-failed", str(caught.exception), evidence)
        self._checkpoint(request)
        self.assertEqual((self._state(request).state, self._state(request).reason),
                         ("blocked", "producer-finalize-refused"))
        route_file.write_bytes(original)
        self.assertNotEqual(T._finalize_refusal_evidence(self.root, record), evidence)
        self.assertEqual(self._state(request).state, "pending")

    def test_join_skips_settlement_and_notice_never_recommends_a_repeat_dispatch(self):
        begin, unused, successor, started, record = self._handoff_cycle("refusal-hold-join")
        self.write_output(started, "plans/hold/plan.md")
        self._close(successor)
        _binding, request = self._record_superseded_refusal(begin, record)
        import dispatch_supervision
        from dispatch_completion_join import _join_snapshot
        metadata = self._write_owner_row(parent_sid="fixture-parent",
                                         parent_completion_delivery="opencode-turn",
                                         route_node="__owner__")
        row = self._join_row(metadata)
        settlement_calls = []
        notices = []

        def settlement(child_row, _previous=None):
            settlement_calls.append(child_row.attempt_id)
            return {"attempt_id": child_row.attempt_id, "closed": False,
                    "reason": "should-not-be-called"}

        def fake_materialize(jobs, attempts, *, reason):
            notices.append((set(attempts), reason))
            return []

        with mock.patch.object(T, "_historical_request", return_value=request), \
             mock.patch.object(dispatch_supervision, "materialize", side_effect=fake_materialize):
            receipt = _join_snapshot(
                jobs=self.jobs, initial=[row], refresh=lambda _attempts: [row],
                identity={"parent_attempt_id": self.owner},
                interval=0.01, timeout=0.0, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=self.jobs, settlement=settlement,
            )
        self.assertEqual(settlement_calls, [])
        self.assertEqual(notices, [({self.owner}, "closure-blocked")])
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["children"][0]["reason"],
                         "closure-blocked:producer-finalize-refused")
        # The notice text comes from the real recorded refusal on this row,
        # not from the mock in the join above.
        with mock.patch.object(T, "_historical_request", return_value=request):
            notice = dispatch_supervision.materialize(
                self.jobs, {self.owner}, reason="closure-blocked")[0]
            text = dispatch_supervision.render_text(notice["receipt"])
        self.assertIn("holds a deterministic producer finalize refusal", text)
        self.assertIn("not retried automatically on the same evidence", text)
        self.assertNotIn("fresh dispatch of the same route node", text)
        self.assertNotIn("manual repair of the marker/evidence", text)


class ProducerFinalizeForkSettlementTest(unittest.TestCase):
    """The verified-handoff fork through the real terminal settlement.

    Round 2 found that a successor seal released the binding hold but the next
    settle retried `completion-route-composite-mismatch` forever. These inputs
    run the production `settle_terminal_commit` / `settle_owner_completion`
    path (the `TerminalTransactionIntegrationTest` fixture and its
    `crash_after="close-after"` checkpoint), never a settlement stub.
    """

    def setUp(self):
        self.fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.P = PRODUCER_FIXTURE.P
        self.R = PRODUCER_FIXTURE.R
        self.root = self.fixture.root
        self.jobs = self.fixture.jobs
        self.owner = "att-fork-owner"

    def _prepared(self):
        return self.fixture._prepare_fixture("claude", "autopilot-code", owner=self.owner)

    def _continuation(self, route, reason):
        first = route["nodes"][0]["id"]
        successor = self.R.build_continuation_route(
            route, resume_from_node=first, requested_boundary=first,
            reason=reason, artifact_root=self.root)
        path = self.R.canonical_route_path(self.root, successor["route_id"])
        self.R.publish_continuation_route(successor, route, path)
        return successor, path

    def _row(self, status, slug, metadata, cwd):
        return (f"2026-09-08T00:00:00Z\t{status}\t{cwd}\t{cwd}\t{slug}\t"
                + ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n")

    def _child_row(self, route, node, attempt):
        return dict(attempt_schema_version=2, attempt_id=attempt, parent_attempt_id=self.owner,
                    dispatch_depth=2, transport="headless", execution_surface="registered-headless",
                    registered_worker="1", fallback_hop="same-harness-headless", harness="codex",
                    route_id=route["route_id"], route_hash=route["route_hash"],
                    route_node=node["id"], failure_class="pass",
                    launch_outcome="reaped-before-publish")

    def _handoff(self, route, successor):
        import route_parent_close

        def close(source, *, jobs=None):
            return {"successor": successor} if source["route_id"] == route["route_id"] else None

        return mock.patch.object(route_parent_close, "verified_owner_pin_handoff_close",
                                 side_effect=close)

    def _binding(self, route, record):
        binding = {
            "schema_version": 1, "contract": T.CONTRACT,
            "owner_attempt_id": self.owner, "route_file": str(
                self.R.canonical_route_path(self.root, route["route_id"])),
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "artifact_root": str(self.root),
            "root_identity": {"repository_id": PRODUCER_FIXTURE.REPO_ID,
                              "artifact_root_id": PRODUCER_FIXTURE.ROOT_ID},
            "campaign_id": record["campaign_id"], "cycle_id": record["cycle_id"],
            "producer_id": record["producer_id"],
            "cycle_record_digest": T.cycle_identity_digest(record),
            "observed_state": record["state"],
        }
        T._atomic_json(T.producer_binding_path(self.root, route["route_id"], self.owner),
                       binding, exclusive=True)
        return binding

    def _settle_env(self):
        return {"AGENT_DISPATCH_JOBS": str(self.jobs),
                "AGENT_ARTIFACT_ROOT": str(self.root)}

    def _join_after(self, request, metadata):
        from dispatch_completion_join import ChildRow, _join_snapshot
        meta = dict(metadata, attempt_schema_version="2", launch_outcome="reaped-before-publish",
                    parent_sid="fixture-parent", parent_completion_delivery="opencode-turn",
                    route_node="__owner__")
        raw = "\t".join(["2026-10-31T00:00:00Z", "done", str(self.root), str(self.root), "owner",
                         ",".join(f"{key}={value}" for key, value in meta.items())])
        row = ChildRow(order=0, status="done", slug="owner", attempt_id=self.owner,
                       raw=raw, metadata=meta)
        settlement_calls = []

        def settlement(child_row, _previous=None):
            settlement_calls.append(child_row.attempt_id)
            return {"attempt_id": child_row.attempt_id, "closed": False,
                    "reason": "should-not-be-called"}

        with mock.patch.object(T, "_historical_request", return_value=request):
            receipt = _join_snapshot(
                jobs=self.jobs, initial=[row], refresh=lambda _attempts: [row],
                identity={"parent_attempt_id": self.owner},
                interval=0.01, timeout=0.0, liveness_command=None,
                liveness_probe_timeout=1.0, env=None, recovery=None,
                observation_jobs=None, settlement=settlement,
            )
        return settlement_calls, receipt

    def test_a_successor_seal_then_real_settlement_holds_instead_of_retrying(self):
        route, route_file, jobs, _owner, cycle, _report, _request = self._prepared()
        self.fixture._closed_owner(jobs, self.owner)
        from dispatch_completion_join import exact_attempt_row
        metadata = exact_attempt_row(jobs, self.owner).metadata
        request = T.TerminalCommitRequest(route_file, self.owner, jobs, self.root)
        crashed = T.settle_terminal_commit(
            request, T.TerminalCommitServices(crash_after="close-after"))
        self.assertEqual(crashed.result, "recoverable", crashed)
        self.assertEqual(json.loads(T._commit_state_path(request).read_text())["state"],
                         "route-closed")

        successor, successor_file = self._continuation(route, "owner-pin-handoff")
        node = next(node for node in successor["nodes"] if node.get("terminal") is True)
        child = "att-successor-report"
        jobs.write_text(jobs.read_text() + self._row(
            "open", "report2", self._child_row(successor, node, child), route["cwd"]))
        artifact = self.fixture.write_output(cycle, "plans/fork/successor.md",
                                             b"verified successor report\n")
        self.R.complete_node(successor, node, node["id"], artifact, attempt_id=child, jobs=jobs)
        outcome, _ = self.R.close_route(successor, successor_file, commit="a" * 40,
                                        summary="fixture")
        self.assertTrue(outcome["terminal_gate_proven"], outcome)
        unused = [self._continuation(route, f"never-run-{index}")[0] for index in (1, 2)]

        record = self.P.read_cycle_record(self.root, cycle["cycle_id"])
        binding = self._binding(successor, record)
        with self._handoff(route, successor):
            sealed = self.P.finalize_exact_cycle(
                self.root, cycle_id=record["cycle_id"], expected_binding=binding)
        self.assertEqual(sealed["status"], "sealed")
        self.assertEqual(sorted(row["route_id"] for row in sealed["skipped_continuations"]),
                         sorted(row["route_id"] for row in unused))
        # The successor seal released the old binding hold; the next settle is
        # a fresh judgment of the sealed manifest, not a hold.
        self.assertEqual(T.owner_completion_state(jobs, "done", metadata).state, "pending")

        with self._handoff(route, successor), mock.patch.dict(os.environ, self._settle_env()):
            settled = T.settle_owner_completion(jobs, "done", metadata)
            state = T.owner_completion_state(jobs, "done", metadata)
        self.assertEqual(settled.result, "needs-owner", settled)
        self.assertEqual(settled.reason, "producer-finalize-failed")
        self.assertIn("completion-route-composite-mismatch", settled.detail)
        self.assertEqual((state.state, state.reason), ("blocked", "producer-finalize-refused"))
        refusal = T.last_owner_refusal(request)
        self.assertTrue(str(refusal.get("evidence") or "").startswith("sha256:"))
        settlement_calls, receipt = self._join_after(request, metadata)
        self.assertEqual(settlement_calls, [])
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(receipt["children"][0]["reason"],
                         "closure-blocked:producer-finalize-refused")

    def test_an_old_fork_refusal_settles_the_verified_successor_end_to_end(self):
        import hashlib
        from dispatch_completion_join import exact_attempt_row

        route, route_file, jobs, _owner, cycle, _report, _request = self._prepared()
        successor, successor_file = self._continuation(route, "owner-pin-handoff")
        node = next(node for node in successor["nodes"] if node.get("terminal") is True)
        child = "att-successor-report"
        owner_meta = dict(attempt_id=self.owner, worker_type="owner", unit="_kernel/owner",
                          dispatch_depth="1", registered_worker="1", harness="claude",
                          owner_route_file=str(successor_file),
                          owner_route_id=successor["route_id"],
                          owner_route_hash=successor["route_hash"])
        jobs.write_text(self._row("open", "owner", owner_meta, route["cwd"])
                        + self._row("open", "report2",
                                    self._child_row(successor, node, child), route["cwd"]))
        artifact = self.fixture.write_output(cycle, "plans/fork/successor.md",
                                             b"verified successor report\n")
        self.R.complete_node(successor, node, node["id"], artifact, attempt_id=child, jobs=jobs)
        with self._handoff(route, successor):
            self.assertTrue(self.R.bind_continuation_cycle(self.root, route, successor)["bound"])
            begun = self.P.begin(self.root, route_file=successor_file,
                                 capability=successor["capability"],
                                 intensity=successor["effective_intensity"],
                                 jobs=jobs, owner_attempt_id=self.owner)
            self.assertEqual(begun["cycle_id"], cycle["cycle_id"])
            self.fixture._closed_owner(jobs, self.owner)
        metadata = exact_attempt_row(jobs, self.owner).metadata
        request = T.TerminalCommitRequest(successor_file, self.owner, jobs, self.root)
        crashed = T.settle_terminal_commit(
            request, T.TerminalCommitServices(crash_after="close-after"))
        self.assertEqual(crashed.result, "recoverable", crashed)
        self.assertEqual(json.loads(T._commit_state_path(request).read_text())["state"],
                         "route-closed")

        # The never-run resume candidates appear after the owner's route closed
        # -- the order the [eb] lineage-fork refusal was judged on.
        unused = [self._continuation(route, f"never-run-{index}")[0] for index in (1, 2)]
        detail = "cycle-route-binding-mismatch:lineage-fork: rt-a:rt-b,rt-c"
        for _ in range(5):
            T._record_attempt(request, "producer-finalize-failed", detail)
        event = hashlib.sha256(f"producer-finalize-failed:{detail}".encode()).hexdigest()
        attempt_path = T._commit_state_path(request).parent / "attempts" / f"{event}.json"
        before = json.loads(attempt_path.read_text())
        self.assertEqual(before["count"], 5)
        # An old record without evidence is not held: the fixed code judges it
        # again rather than leaving the attempt blocked.
        self.assertFalse(T._finalize_refusal_held(request, "route-closed"))

        with self._handoff(route, successor), mock.patch.dict(os.environ, self._settle_env()):
            settled = T.settle_owner_completion(jobs, "done", metadata)
            state = T.owner_completion_state(jobs, "done", metadata)
        self.assertEqual(settled.result, "completed", settled)
        self.assertEqual(json.loads(T._commit_state_path(request).read_text())["state"],
                         "owner-envelope-sealed")
        stored = self.P.read_cycle_record(self.root, cycle["cycle_id"])
        self.assertEqual(stored["state"], "sealed")
        manifest = json.loads((Path(cycle["cycle_dir"]) / "manifest.json").read_text())
        self.assertEqual([row["route_id"] for row in manifest["routes"]],
                         [successor["route_id"]])
        self.assertEqual(sorted(row["route_id"] for row in stored["skipped_continuations"]),
                         sorted(row["route_id"] for row in unused))
        self.assertEqual((state.state, state.reason), ("complete", ""))
        after = json.loads(attempt_path.read_text())
        self.assertEqual((after["count"], after["first_ns"]),
                         (before["count"], before["first_ns"]))


class TerminalCommitCatalogVerdictTest(unittest.TestCase):
    """The terminal commit's close computes the reader's catalog verdict, a record only."""

    def test_a_sealed_catalog_path_broken_right_after_the_claim_still_closes_not_current(self):
        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        catalog = Path(fixture._tmp.name) / "catalog-a"
        catalog.mkdir()
        compile_route = PRODUCER_FIXTURE.R.compile_route

        def sealed_under_catalog_a(*args, **kwargs):
            route = compile_route(*args, **kwargs)
            route["validation_basis"]["registry_root"] = str(catalog)
            route["registry_digest"] = route["capability_registry_digest"] = "sha256:" + "1" * 64
            route["route_hash"] = T.route_identity.route_hash(route)
            route["route_id"] = T.route_identity.route_id_from_hash(route["route_hash"])
            return route

        with mock.patch.object(PRODUCER_FIXTURE.R, "compile_route", sealed_under_catalog_a):
            route, route_file, jobs, _owner, _cycle, _artifact, request = fixture._prepare_fixture()
        claim = T.dispatch_contract.claim_terminal_route_locked

        def claim_then_break_catalog(*args, **kwargs):
            claimed = claim(*args, **kwargs)
            # A link to itself: Path.resolve() raises RuntimeError on Python 3.12; another
            # version may raise OSError or not raise. The close records False either way.
            catalog.rmdir()
            os.symlink(catalog, catalog)
            return claimed

        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs)}), \
                mock.patch.object(T.dispatch_contract, "claim_terminal_route_locked", claim_then_break_catalog):
            settled = T.settle_terminal_commit(request)
        self.assertTrue(catalog.is_symlink())
        self.assertEqual(settled.result, "completed", settled)
        outcome = json.loads(PRODUCER_FIXTURE.R.outcome_path(route_file).read_text(encoding="utf-8"))
        self.assertIs(outcome["terminal_gate_proven"], True)
        self.assertIs(outcome["registry_current"], False)



class LegItemsInSealedSummaryTest(unittest.TestCase):
    """The sealed completion summary reads the leg's `done_when` items files (WORKFLOW §0.5)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.slot = self.root / "slot"
        self.slot.mkdir()
        self.report = self.root / "final_report.md"
        self.report.write_text("## 검증\n- 가상 확인\n\n## 남은 것\n- 없음\n", encoding="utf-8")
        self.route = {"route_id": "rt-1111111111111111", "route_hash": "sha256:" + "1" * 64,
                      "capability": "autopilot-code", "cwd": str(self.root), "artifact_root": str(self.root)}
        self.request = SimpleNamespace(jobs=str(self.root / "jobs.log"), owner_attempt_id="att-owner",
                                       route_file=str(self.root / "route.json"))
        os.environ["FLEET_NOW_LANG"] = "Korean"
        self.addCleanup(os.environ.pop, "FLEET_NOW_LANG", None)

    def seal(self, items):
        with mock.patch("route_plan.route_leg_items", return_value=items) as read:
            T._seal_completion_summary(self.request, self.route, self.report, self.slot)
        return read, (self.slot / "completion-summary.md").read_text(encoding="utf-8")

    def test_an_unmet_item_is_named_and_the_report_saying_nothing_remains_does_not_hide_it(self):
        read, text = self.seal({"ids": ["d1", "d2"], "unmet": ["d2"], "unconfirmed": [],
                                "texts": {"d1": "첫째", "d2": "둘째를 집계한다"}})
        read.assert_called_once_with(self.route, self.report, jobs=self.request.jobs)
        self.assertIn("결과: 끝남 — 실패·못 한 것 있음(아래)", text)
        self.assertIn("d2 미충족: 둘째를 집계한다", text)
        self.assertNotIn("남은 것: 없음", text)

    def test_without_a_reading_the_summary_is_what_it_was(self):
        for reading in (None,):
            with self.subTest(reading=reading):
                self.slot = self.root / "plain"
                self.slot.mkdir(exist_ok=True)
                _, text = self.seal(reading)
                self.assertIn("결과: 완료", text)
                self.assertNotIn("미충족", text)

    def test_the_sealed_summary_says_how_code_work_stands_to_the_shared_spec(self):
        Path(self.request.route_file).with_name("route.outcome.json").write_text(json.dumps({"head_commit": "b" * 40}))
        def seal(name, report="## 바뀐 것\n- 화면\n", publication=None):
            if report:
                self.report.write_text(report, encoding="utf-8")
            slot = self.root / "slots" / name                         # one route's closes lie side by side
            slot.mkdir(parents=True)
            T._seal_completion_summary(self.request, self.route, report and self.report, slot, publication=publication)
            return (slot / "completion-summary.md").read_text(encoding="utf-8")
        reference = self.root / "shared/spec/ref_1/reference.json"
        reference.parent.mkdir(parents=True)
        reference.write_text("{}")
        self.assertIn("명세: 확인 안 됨", seal("first"))
        self.assertNotIn("명세:", seal("second"))                       # said once for this route
        self.assertIn("명세: 안 바꿈 — 작업자의 말: 「결함 수정」", seal("third", "- spec-significance: 결함 수정\n"))
        # A report that names a carrier marker in that line still has its sealed summary read back whole.
        import work_intent
        with mock.patch.object(T, "terminal_slot", return_value=self.root / "slots/marker"):
            text = seal("marker", "- spec-significance: PRD uses HEARTING_RECEIPT_V1 as a wire format.\nPRD는 고치지 않았다.\n")
            Path(self.request.route_file).write_text(json.dumps(self.route), encoding="utf-8")
            self.assertEqual(work_intent.sealed_summary({"route_file": self.request.route_file}, "att-owner"), text.strip())
        self.assertIn("명세: 안 바꿈 — 작업자의 말: 「PRD는 고치지 않았다.」", text)
        # A close without a report keeps its summary, and still names a publication that did not happen.
        self.assertIn("명세: 보류 — 게시 안 됨: x", seal("fourth", None, {"status": "pending", "detail": "x"}))
        self.assertNotIn("명세:", seal("fifth", None))

    def test_an_unreadable_items_reading_leaves_the_summary_unchanged_and_never_fails_the_commit(self):
        self.slot = self.root / "broken"
        self.slot.mkdir()
        with mock.patch("route_plan.route_leg_items", side_effect=OSError("unreadable")):
            T._seal_completion_summary(self.request, self.route, self.report, self.slot)
        self.assertIn("결과: 완료", (self.slot / "completion-summary.md").read_text(encoding="utf-8"))
        self.assertIsNone(T._leg_items(self.request, {"route_id": None}, None))


class ReviewAndCorrectionInSealedSummaryTest(unittest.TestCase):
    """The sealed summary says whether a review is still called for and how this same work takes a fix."""

    HEAD, START = "a" * 40, "b" * 40

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.report = self.root / "report.md"
        self.report.write_text("## 검증\n- 시험 통과\n", encoding="utf-8")
        self.jobs = self.root / "jobs.log"
        language = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        language.start(); self.addCleanup(language.stop)
        self.slots = 0

    SOLO = [{"id": "one-shot", "unit": "_kernel/owner", "dispatch_depth": 1}]
    REVIEW = {"id": "impl-review", "kind": "review-worker", "unit": "qa/code-review",
              "completion_gate": "code-impl-review", "dispatch_depth": 2}
    TEAM = [{"id": "execute", "unit": "dev/backend", "dispatch_depth": 2},
            {"id": "plan-check", "kind": "review-worker", "unit": "qa/plan-review", "dispatch_depth": 2}, REVIEW]

    def lines(self, *, nodes=None, lines=42, profile="deep", harness="claude", outcome=(), reviewer=None,
              reason="", source=None, **route):
        """The `검토:` and `고칠 것이 나오면:` lines of one sealed summary."""
        route = {"route_id": "rt-1111111111111111", "route_hash": "sha256:" + "1" * 64, "capability": "autopilot-code",
                 "cwd": str(self.root), "artifact_root": str(self.root), "source_commit": self.START,
                 "source_repository": {"git_common_dir": {"path": str(self.root / ".git")}},
                 "nodes": self.SOLO if nodes is None else nodes, **route}
        route_file = self.root / "route.json"
        (self.root / "route.outcome.json").write_text(json.dumps({"head_commit": self.HEAD, **dict(outcome)}))
        rows = [("att-owner", {"worker_type": "owner", "harness": harness, "model_profile": profile, "model_source": source,
                               "failure_class": "pass", "reconcile_reason": reason})]
        if reviewer is not None:
            rows.append(("att-reviewer", {"worker_type": "review", **reviewer}))
        self.jobs.write_text("".join(
            f"2026-12-24T00:00:00Z\tdone\t/r\t/w\tt\tattempt_schema_version=2,attempt_id={aid},"
            + ",".join(f"{k}={v}" for k, v in meta.items() if v is not None) + "\n" for aid, meta in rows))
        self.slots += 1
        slot = self.root / f"slot-{self.slots}"
        slot.mkdir()
        request = SimpleNamespace(jobs=str(self.jobs), owner_attempt_id="att-owner", route_file=str(route_file))
        counted = {"side_effect": lines} if isinstance(lines, Exception) or callable(lines) else {"return_value": lines}
        with mock.patch("deliverables.product_lines", **counted) as count:
            T._seal_completion_summary(request, route, self.report, slot)
        self.counted = count.call_args
        text = (slot / "completion-summary.md").read_text(encoding="utf-8")
        self.assertIn(f"산출물: {self.report}", text)
        return ([line for line in text.splitlines() if line.startswith("검토:")],
                [line for line in text.splitlines() if line.startswith("고칠 것이 나오면:")])

    NOT_RUN = ["검토: 하지 않습니다 — 제품 코드 42줄, deep 등급이 만듦"]
    NONE_YET = ["검토: 작업 안에는 아직 없음 — 제품 코드 42줄. 필요하면 --unit qa/code-review로 한 번"]
    PASSED = ["검토: 작업 안에서 통과했습니다 — 다시 띄우지 않습니다"]

    def test_a_small_change_made_at_the_deep_tier_reads_the_same_from_every_harness(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.assertEqual(self.lines(harness=harness)[0], self.NOT_RUN)
                self.assertEqual(self.counted, mock.call(str(self.root / ".git"), self.HEAD))
                self.assertEqual(self.lines(harness=harness, profile="balanced")[0], self.NONE_YET)
        self.assertEqual(self.lines(profile=None)[0], self.NONE_YET)      # no recorded tier claims none
        self.assertIn("제품 코드 218줄", self.lines(lines=218)[0][0])

    def test_a_pinned_model_is_not_called_the_tier_it_runs_under(self):
        for source in ("pin", "pin+capacity"):
            self.assertEqual(self.lines(source=source)[0], self.NONE_YET)
        for source in ("profile", "profile+capacity", "profile+diversity"):
            self.assertEqual(self.lines(source=source)[0], self.NOT_RUN)

    def test_a_review_inside_the_work_counts_only_on_its_own_pass(self):
        closed = {"review_independence": {"impl-review": {"review_independence": "independent",
                                                         "reviewer_identity": "att-reviewer"}}}
        for nodes in (self.TEAM, [*self.SOLO, self.REVIEW]):
            self.assertEqual(self.lines(nodes=nodes, outcome=closed, reviewer={"failure_class": "pass"})[0], self.PASSED)
            # Closed over a FAIL, by the owner itself or not recorded: not a passed review, and not "not run" either.
            self.assertEqual(self.lines(nodes=nodes, outcome=closed, reviewer={"failure_class": "fail"})[0], self.NONE_YET)
            for state in ("owner-overridden", "degraded"):
                over = {"review_independence": {"impl-review": {"review_independence": state, "reviewer_identity": "att-owner"}}}
                self.assertEqual(self.lines(nodes=nodes, outcome=over)[0], self.NONE_YET)
            self.assertEqual(self.lines(nodes=nodes)[0], self.NONE_YET)
            self.assertEqual(self.lines(nodes=nodes, outcome=closed)[0], [])   # its reviewer's row cannot be read
        # A plan review is not a review of the code.
        self.assertEqual(self.lines(nodes=self.TEAM[:2])[0], self.NONE_YET)

    def test_after_a_review_that_passed_beside_the_work_only_the_later_lines_count(self):
        seen = {"commit": "c" * 40, "later": 1, "route_id": "rt-" + "2" * 16, "attempt_id": "att-2"}

        def review(whole, later, passed=seen, **case):
            def count(common, head, *, since=None):
                return whole if since is None else later if since == seen["commit"] else self.fail(since)
            with mock.patch("review_seen.last_passed", side_effect=[passed]) as asked, \
                    mock.patch("deliverables.default_branch", return_value="d" * 40):
                line = self.lines(lines=count, **case)[0]
            self.asked = asked.call_args
            return line

        self.assertEqual(review(300, 12), ["검토: 하지 않습니다 — 앞 검토가 통과한 뒤 제품 코드 12줄, deep 등급이 만듦"])
        self.assertEqual(self.asked, mock.call(str(self.jobs), str(self.root), str(self.root), self.HEAD, "d" * 40))
        after = ["검토: 앞 검토가 통과한 뒤 제품 코드 {}줄이 바뀜. 필요하면 --unit qa/code-review로 한 번"]
        self.assertEqual(review(300, 80), [after[0].format(80)])
        self.assertEqual(review(300, 12, profile="balanced"), [after[0].format(12)])
        whole = [self.NONE_YET[0].replace("42줄", "300줄")]
        for passed, later in ((None, 12), (seen, None), (seen, 300), (seen, 900), (OSError("nas"), 12)):
            self.assertEqual(review(300, later, passed), whole)
        # A change this small needs no look at earlier reviews.
        self.assertEqual(review(42, 12), self.NOT_RUN)
        self.assertIsNone(self.asked)

    def test_what_is_not_known_adds_no_review_line(self):
        for name, case in {"no commit": {"outcome": {"head_commit": self.START}}, "no head": {"outcome": {"head_commit": None}},
                           "not counted": {"lines": None}, "count failed": {"lines": OSError("nas")},
                           "no repository": {"source_repository": None}, "not a code work": {"capability": "autopilot-research"},
                           "a unit": {"capability": "unit", "nodes": [{"id": "unit", "unit": "qa/code-review", "dispatch_depth": 1}]},
                           "ended with findings": {"reason": "completed-audit-with-findings"}}.items():
            with self.subTest(name):
                self.assertEqual(self.lines(**case)[0], [])

    def test_the_correction_line_is_the_command_a_start_receipt_prints_and_only_where_it_is_taken(self):
        from parent_next_directive import correction_command
        command = correction_command("att-owner", str(self.jobs), agent_home=Path(T.__file__).resolve().parents[1])
        self.assertIn("capability-route.py correct", command)
        for taken in ({}, {"nodes": self.TEAM}, {"nodes": [self.REVIEW, *self.SOLO]},
                      {"profile": "balanced"}, {"lines": None}):
            self.assertEqual(self.lines(**taken)[1], [f"고칠 것이 나오면: {command} --message-file <글>"])
        for refused in ({"route_plan": {"index": 0}}, {"parent_cycle_id": "cyc_x"}, {"nodes": [self.REVIEW]},
                        {"capability": "unit", "nodes": [{"id": "unit", "unit": "qa/code-review", "dispatch_depth": 1}]}):
            self.assertEqual(self.lines(**refused)[1], [])
        with mock.patch("work_start.takes_correction", side_effect=OSError("lineage")):
            review, correct = self.lines()
        self.assertEqual((review, correct), (self.NOT_RUN, []))


class SameModelReviewNoteTest(unittest.TestCase):
    """The completion summary names a review that judged with its producer's model, and why."""

    def _record(self, status, /, **meta):
        meta.setdefault("worker_type", "review")
        return SimpleNamespace(status=status,
                               completion_metadata=lambda row=dict(meta): row)

    def _notes(self, records):
        view = SimpleNamespace(completion_related=lambda *_args: list(records))
        request = SimpleNamespace(jobs="/nonexistent/jobs.log", owner_attempt_id="att-owner")
        with mock.patch("dispatch_registry_cache.registry_view", return_value=view):
            return T._same_model_reviews(request, {"route_id": "rt-x", "route_hash": "sha256:x"})

    def test_latest_started_run_per_review_node_with_its_reason(self):
        passed = {"note": "completed-marker", "failure_class": "pass"}
        rows = [
            self._record("done", route_node="impl-review", launch_started="1", model="sonnet",
                         model_diversity="same-model", **passed),
            self._record("done", route_node="impl-review", launch_started="1", model="haiku",
                         model_diversity="rotated", **passed),
            self._record("done", route_node="impl-review-alternative", launch_started="1", model="fable",
                         model_diversity="same-model-selected", **passed),
            self._record("done", route_node="test", launch_started="0", model="sonnet",
                         model_diversity="same-model", **passed),
            self._record("done", route_node="plan-check", launch_started="1", model="opus",
                         model_diversity="same-model", **passed),
            self._record("done", route_node="plan-check-alternative", launch_started="1", model="opus",
                         model_diversity="same-model-unchecked", **passed),
        ]
        self.assertEqual(self._notes(rows), [("impl-review-alternative", "fable", "same-model-selected"),
                                             ("plan-check", "opus", "same-model"),
                                             ("plan-check-alternative", "opus", "same-model-unchecked")])
        request = SimpleNamespace(jobs="/nonexistent/jobs.log", owner_attempt_id="att-owner")
        with mock.patch("dispatch_registry_cache.registry_view", side_effect=OSError("unreadable")):
            self.assertEqual(T._same_model_reviews(request, {"route_id": "rt-x"}), [])

    def test_a_latest_run_without_a_verdict_is_not_named(self):
        crashed = {"note": "dead-worker-fail", "failure_class": "fail"}
        cases = {
            "crash": [self._record("done", route_node="rev", launch_started="1", model="opus",
                                   model_diversity="same-model", **crashed)],
            "capacity": [self._record("done", route_node="rev", launch_started="1", model="opus",
                                      model_diversity="same-model-selected",
                                      note="usage-limit-pause", failure_class="fail")],
            "running": [self._record("running", route_node="rev", launch_started="1", model="opus",
                                     model_diversity="same-model", note="")],
            "verdict-then-verdictless": [
                self._record("done", route_node="rev", launch_started="1", model="opus",
                             model_diversity="same-model", note="completed-marker", failure_class="pass"),
                self._record("done", route_node="rev", launch_started="1", model="opus",
                             model_diversity="same-model", **crashed),
            ],
        }
        for name, rows in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self._notes(rows), [])

    def test_damaged_conflicts_on_other_rows_do_not_hide_a_legit_review(self):
        passed = {"note": "completed-marker", "failure_class": "pass"}
        rows = [
            # An unrelated node's latest row carries malformed conflict evidence.
            self._record("done", route_node="other-review", launch_started="1", model="sonnet",
                         model_diversity="rotated", terminal_conflicts_b64="!",
                         note="completed-marker", failure_class="pass"),
            # An already-replaced attempt of the legit node is damaged too; the
            # latest started run judged, so the node is still named.
            self._record("done", route_node="rev", launch_started="1", model="opus",
                         model_diversity="same-model", terminal_conflicts_b64="!",
                         note="dead-worker-fail", failure_class="fail"),
            self._record("done", route_node="rev", launch_started="1", model="opus",
                         model_diversity="same-model", **passed),
            # A same-model candidate whose own conflicts field is damaged is
            # excluded alone; its legit neighbour stays named.
            self._record("done", route_node="rev-bad", launch_started="1", model="opus",
                         model_diversity="same-model", terminal_conflicts_b64="!", **passed),
        ]
        self.assertEqual(self._notes(rows), [("rev", "opus", "same-model")])

    def test_a_blocking_verdict_and_an_unstarted_retry_stay_named(self):
        rows = [
            self._record("done", route_node="rev-block", launch_started="1", model="opus",
                         model_diversity="same-model", note="completed-review-blocking",
                         failure_class="fail"),
            self._record("done", route_node="rev-pass", launch_started="1", model="opus",
                         model_diversity="same-model-unchecked", note="completed-marker",
                         failure_class="pass"),
            self._record("done", route_node="rev-pass", launch_started="0", model="opus",
                         model_diversity="same-model", note="dead-worker-fail", failure_class="fail"),
        ]
        self.assertEqual(self._notes(rows), [("rev-block", "opus", "same-model"),
                                             ("rev-pass", "opus", "same-model-unchecked")])


class CarrierRecordApprovalTest(unittest.TestCase):
    """A waiting carrier may create the completion record only once the result is approved.

    The carriers of all three harnesses call `ensure_completion_record`, which reaches the
    same `materialize_after_terminal_close` the close used. This pins, on a real route, commit
    and producer fixture (settlement and admission are the real functions, only the process
    fact and the stored evidence differ), that an unapproved owner result never becomes a
    completion record, a claim or a body, however often the carrier asks; and that the
    approved one becomes exactly one record.
    """

    NATIVE = OwnerTerminalPlacementReplayTest.NATIVE
    KINDS = (("claude", "claude-parent-runtime"), ("codex", "codex-native-queue"),
             ("opencode", "opencode-turn"))

    def _owner(self, harness, kind):
        import dispatch_completion_join as join
        fixture = PRODUCER_FIXTURE.TerminalTransactionIntegrationTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        route, path, jobs, owner, cycle, review, request = fixture._prepare_fixture(
            harness, "autopilot-spec")
        report = fixture.write_output(cycle, rel="owner-report.md", data=b"verified transaction report\n")
        text = f"artifact: {report}\nverdict: PASS\nblocker: none"
        log = jobs.parent / "owner.jsonl"
        log.write_text("\n".join(json.dumps(r) for r in self.NATIVE[harness](text)) + "\n")
        jobs.write_text(jobs.read_text().replace(
            "worker_type=owner",
            f"attempt_schema_version=2,worker_type=owner,log_file={log},workflow_completion=runtime-v1"))
        lines = jobs.read_text().splitlines()
        for index, line in enumerate(lines):
            fields = line.split("\t")
            meta = T.dispatch_contract.parse_registry_metadata(fields[5])
            if meta.get("attempt_id") != owner:
                continue
            meta.update(execution_surface="registered-headless", transport="headless",
                        fallback_hop="same-harness-headless", failure_class="pass",
                        note="completed-supervisor", launch_outcome="reaped-before-publish",
                        launch_claimed="1", parent_sid="fixture-parent",
                        artifact_root=str(fixture.root), parent_completion_delivery=kind)
            fields[5] = ",".join(f"{k}={v}" for k, v in meta.items())
            lines[index] = "\t".join(fields)
        jobs.write_text("\n".join(lines) + "\n")
        self.assertTrue(T.dispatch_contract.close_attempt_row(jobs, owner, "completed-supervisor"))
        row = join.exact_attempt_row(jobs, owner)
        self.assertEqual(row.metadata["delivery_intent"], "1")
        return fixture, route, jobs, owner, row.metadata

    def _completion_records(self, jobs, meta):
        """Completion records (not supervision notices) for the owner's delivery id."""
        import dispatch_pending_delivery as pending
        root = jobs.resolve().parent
        record = pending.read(root, meta["parent_sid"], meta["delivery_id"])
        return [] if record is None else [record]

    def _supervision_notices(self, jobs):
        found = []
        for path in (jobs.resolve().parent / "pending-delivery").glob("*/*.json"):
            record = json.loads(path.read_text())
            if (record.get("receipt") or {}).get("kind") == "supervision":
                found.append(path.name)
        return sorted(found)

    def _ask(self, jobs, owner, memo, times, start=0.0, step=400.0):
        import dispatch_completion_join as join
        outcome = None
        for turn in range(times):
            outcome = join.ensure_completion_record(
                jobs, owner, memo, interval=5.0, now=start + turn * step)
        return outcome

    def test_unapproved_results_never_become_a_record_then_approval_makes_exactly_one(self):
        from dispatch_contract_process import ProcessQuiescence
        import dispatch_completion_join as join
        route_module = owner_route_binding.ROUTE
        live = ProcessQuiescence("live", "attempt-process-group-live")
        for harness, kind in self.KINDS:
            with self.subTest(parent=kind, held="live-process-group"):
                fixture, route, jobs, owner, meta = self._owner(harness, kind)
                memo = {}
                with mock.patch.object(T.dispatch_contract, "attempt_process_quiescence",
                                       return_value=live):
                    outcome = self._ask(jobs, owner, memo, 6)
                self.assertIsNone(outcome.path)
                self.assertTrue(outcome.wait)
                self.assertEqual(self._completion_records(jobs, meta), [])
                self.assertEqual(
                    sorted((jobs.resolve().parent / "pending-delivery").glob("*/*.claim*")), [])
                # The process drains: the same row, asked again, yields exactly one record.
                outcome = self._ask(jobs, owner, memo, 1, start=10_000.0)
                self.assertIsNotNone(outcome.path, outcome)
                self.assertEqual(len(self._completion_records(jobs, meta)), 1)
                record = self._completion_records(jobs, meta)[0]
                self.assertEqual(record["recipient_kind"], kind)
                self.assertEqual(record["state"], "pending")
                self.assertIsNone(record["claim_owner"])
                again = self._ask(jobs, owner, memo, 3, start=20_000.0)
                self.assertEqual(again.reason, "record-present")
                self.assertEqual(len(self._completion_records(jobs, meta)), 1)
            with self.subTest(parent=kind, held="marker-absent"):
                fixture, route, jobs, owner, meta = self._owner(harness, kind)
                completion = route_module.completion_dir(route["route_id"], jobs=jobs)
                markers = sorted(completion.glob("*.json"))
                self.assertTrue(markers)
                for marker in markers:
                    marker.unlink()
                outcome = self._ask(jobs, owner, {}, 4)
                self.assertIsNone(outcome.path)
                self.assertEqual(self._completion_records(jobs, meta), [])
            with self.subTest(parent=kind, held="other-attempt-bound"):
                fixture, route, jobs, owner, meta = self._owner(harness, kind)
                completion = route_module.completion_dir(route["route_id"], jobs=jobs)
                for marker in sorted(completion.glob("*.json")):
                    body = json.loads(marker.read_text())
                    body["attempt_id"] = "att-some-other-attempt"
                    marker.write_text(json.dumps(body))
                outcome = self._ask(jobs, owner, {}, 4)
                self.assertIsNone(outcome.path)
                self.assertEqual(self._completion_records(jobs, meta), [])
            with self.subTest(parent=kind, held="evidence-unreadable"):
                fixture, route, jobs, owner, meta = self._owner(harness, kind)
                with mock.patch.object(T, "_commit_state_path", side_effect=OSError("unreadable")):
                    outcome = self._ask(jobs, owner, {}, 4)
                self.assertIsNone(outcome.path)
                self.assertEqual(self._completion_records(jobs, meta), [])

    def test_repeated_asks_on_a_pending_owner_add_no_duplicate_side_effects(self):
        from dispatch_contract_process import ProcessQuiescence
        import dispatch_completion_join as join
        live = ProcessQuiescence("live", "attempt-process-group-live")
        fixture, route, jobs, owner, meta = self._owner("claude", "claude-parent-runtime")
        root = jobs.resolve().parent
        with mock.patch.object(T.dispatch_contract, "attempt_process_quiescence", return_value=live):
            self._ask(jobs, owner, {}, 1)
            notices = self._supervision_notices(jobs)
            duties = sorted(path.name for path in (root / "peer-obligations").glob("**/*.json")) \
                if (root / "peer-obligations").is_dir() else []
            started = time.monotonic()
            for turn in range(20):
                join.materialize_after_terminal_close(jobs, owner)
            per_call = (time.monotonic() - started) / 20
            self.assertEqual(self._supervision_notices(jobs), notices)
            after = sorted(path.name for path in (root / "peer-obligations").glob("**/*.json")) \
                if (root / "peer-obligations").is_dir() else []
            self.assertEqual(after, duties)
        self.assertEqual(self._completion_records(jobs, meta), [])
        print(f"carrier-record-approval: notices={len(notices)} duties={len(duties)} "
              f"seconds-per-pending-call={per_call:.3f}")

    def test_backoff_calls_the_creator_on_first_absence_on_change_and_after_the_wait(self):
        from dispatch_contract_process import ProcessQuiescence
        import dispatch_completion_join as join
        live = ProcessQuiescence("live", "attempt-process-group-live")
        fixture, route, jobs, owner, meta = self._owner("claude", "claude-parent-runtime")
        calls = []
        real = join.materialize_after_terminal_close

        def counted(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        memo = {}
        with mock.patch.object(T.dispatch_contract, "attempt_process_quiescence", return_value=live), \
             mock.patch.object(join, "materialize_after_terminal_close", side_effect=counted):
            # A first absence; asks inside the 5 s wait; then waits of 10 s, 20 s, 40 s, 80 s (capped at 300 s).
            seen = []
            for now in (0.0, 1.0, 4.0, 5.0, 6.0, 14.0, 15.0, 100.0, 400.0, 1000.0):
                join.ensure_completion_record(jobs, owner, memo, interval=5.0, now=now)
                seen.append(len(calls))
        self.assertEqual(seen, [1, 1, 1, 2, 2, 2, 3, 4, 5, 6])
        self.assertLessEqual(memo["backoff"], join.RECORD_WAIT_BACKOFF_CAP_SECONDS)


if __name__ == "__main__":
    unittest.main()
