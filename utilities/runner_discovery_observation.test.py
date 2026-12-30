#!/usr/bin/env python3
"""Real ordinary-runner discovery outages and Fleet duplicate observations.

All state is private. Native delivery and external recovery endpoints are fake;
locks, stores, read passes, discovery, ledger parsing and readiness threads are real.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import fcntl
import importlib.util
import json
import math
import os
import select
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from split_module_fixture import patch_split

ROOT = Path(os.environ.get("AGENT_HOME", Path(__file__).resolve().parent.parent)).resolve()
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
spec = importlib.util.spec_from_file_location(
    "runner_observation_fixture", ROOT / "utilities/dispatch_lineage_observation.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
peer, steward = fixture.peer, fixture.steward
pending, handover, tidy, dispatch = fixture.pending, fixture.handover, fixture.tidy, fixture.dispatch

for module, relative in ((steward, "utilities/peer-steward.py"),
                         (handover, "utilities/dispatch_seat_handover.py"),
                         (dispatch, "tools/fleet/collectors/dispatch.py"),
                         (tidy, "utilities/session_tidy.py")):
    assert Path(module.__file__).resolve() == ROOT / relative


class RunnerDiscoveryObservationTest(peer._TmpRootMixin, unittest.TestCase):
    notice = peer.SessionNoticeIntegrationCorrectionTest.notice
    edge = peer.SessionNoticeIntegrationCorrectionTest.edge
    store = peer.SessionNoticeIntegrationCorrectionTest.store
    duties = peer.SessionNoticeIntegrationCorrectionTest.duties
    transport = peer.SessionNoticeIntegrationCorrectionTest.transport
    prepared_notice = peer.SessionNoticeIntegrationCorrectionTest.prepared_notice
    pending_message = fixture.peer_prompt.ObligationStartupTest.pending_message

    def setUp(self):
        super().setUp()
        os.environ["AGENT_HOME"] = str(ROOT)
        handover._LINEAGE_GRAPH_CACHE.clear()

    def exercise(self, failure="read-none", *, legacy=False, service=False,
                 replace_lock=False, historical=False, no_resend=None):
        inventory = failure.startswith("pending-") or failure.startswith("receipt-")
        store, message = self.pending_message()
        if historical or no_resend and no_resend != "fenced":
            notice, ref, _ = self.prepared_notice("claude", "A", "B", "runner-outage")
            transfer = steward.peer_message._read_pending(ref)
            if no_resend in {"queued", "unverified"}:
                steward.peer_message._save_pending(dict(transfer, state=no_resend))
            elif no_resend == "missing":
                steward.peer_message._pending_path(ref).unlink()
        else:
            with contextlib.ExitStack() as stack:
                if legacy:
                    stack.enter_context(mock.patch.object(
                        steward.peer_obligations, "retain_session_notice", return_value=False))
                notice = self.notice(key="runner-outage")
            self.edge("claude", "A", "B")
            if no_resend == "fenced":
                claim = pending.claim(self.tmp_root, "A", notice["delivery_id"],
                    claim_owner="old-native-queue", lease_seconds=1,
                    require_generation_proof=False, jobs=self.jobs_path)
                pending.prepare_submission_fence(self.tmp_root, "A", notice["delivery_id"],
                    claim_owner=claim["claim_owner"],
                    expected_identity=pending.submission_fence_identity(claim, "B"))
        self.assertEqual(len(self.duties()), 0 if legacy else 1)
        other = tidy.Seat("pane", "unrelated-valid-seat")
        tidy._append_ledger_entry(other, dict(event="start", harness="claude", sid="other"))
        failed_path = tidy._ledger_path(other)
        directory = failed_path.parent
        ledger_before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}
        broken_path = None
        if inventory:
            # Another candidate can be unavailable while A's accepted notice
            # still progresses. Legacy recovery instead fails A's only copy.
            import session_notice
            with mock.patch.object(steward.peer_obligations, "retain_session_notice", return_value=False):
                other_notice = peer._legacy_notice("claude", "other", key="inventory-other",
                    subject="fixture", text="private", jobs=self.jobs_path)
            broken_path = pending.record_path(self.tmp_root, "other", other_notice["delivery_id"])
            broken_path.write_text(json.dumps(dict(other_notice, receipt={})))
            failed_path = (pending.record_path(self.tmp_root, "A", notice["delivery_id"])
                           if legacy else broken_path)
            directory = failed_path.parent
        observed_path_before = ((failed_path.read_bytes(), failed_path.stat().st_mtime_ns)
                                if inventory else None)
        notice_before = pending.read(self.tmp_root, "A", notice["delivery_id"])
        identity = pending.received_ack_identity(notice_before, "A", notice["delivery_id"])
        handover._LINEAGE_GRAPH_CACHE.clear()  # Cold graph; writer retention used the healthy generation.
        unavailable = True
        ordinary_passes, discoveries, messages, delays, workers, contexts = [], [], [], [], [], []
        prepared_messages = []
        watch_calls, batch_calls, external_passes, read_contexts = [], [], [], []
        started = threading.Event()
        real_read, real_stat, real_lstat, real_iterdir = tidy.read_bytes, Path.stat, Path.lstat, Path.iterdir
        real_text = Path.read_text
        real_recipient = handover.record_recipient
        real_begin = steward.peer_obligations.ObligationStore.begin_read_pass
        real_discovery, real_readiness = steward._discover_session_notice_duties, steward._runner_readiness_loop
        real_reconcile = steward._reconcile_obligations
        real_resume_message = steward._resume_message_obligation
        real_create = steward.peer_obligations.ObligationStore.create
        context_type = steward.dispatch_batch_obligations.OwnerSettlementReadContext
        main_thread = threading.current_thread()
        lock_path = store.root / steward.peer_obligations.RUNNER_LOCK_NAME

        def read(path):
            if unavailable and path == failed_path:
                if failure == "read-none":
                    return None
                if failure == "truncated":
                    return b'{"event":"succession",'
                if failure == "relation":
                    return b'{"event":"succession","source":"tidy-clear","sid":"B"}\n'
            return real_read(path)

        def stat(path, *args, **kwargs):
            if unavailable and failure in {"directory-stat", "pending-directory-stat"} and path == directory:
                raise PermissionError("fixture lineage directory stat")
            if unavailable and failure == "pending-record-stat" and path == failed_path:
                raise PermissionError("fixture pending record stat")
            return real_stat(path, *args, **kwargs)

        def lstat(path, *args, **kwargs):
            if unavailable and failure == "ledger-stat" and path == failed_path:
                raise PermissionError("fixture one ledger stat")
            return real_lstat(path, *args, **kwargs)

        def iterdir(path):
            if unavailable and failure in {"enumeration", "pending-enumeration"} and path == directory:
                raise PermissionError("fixture lineage enumeration")
            return real_iterdir(path)

        real_names = handover._ledger_names

        def ledger_names(path, opened):
            if unavailable and failure in {"enumeration", "pending-enumeration"} and path == directory:
                raise PermissionError("fixture lineage enumeration")
            return real_names(path, opened)

        def read_text(path, *args, **kwargs):
            if unavailable and inventory and path == failed_path:
                if failure == "pending-read":
                    raise PermissionError("fixture pending read")
                if failure == "pending-parse":
                    return '{"receipt":'
                if failure.startswith("receipt-"):
                    body = {"null": None, "list": [], "string": "notice", "scalar": 7, "bool": True}
                    return json.dumps(dict(json.loads(real_text(path)), receipt=body[failure[8:]]))
            return real_text(path, *args, **kwargs)

        def recipient(record, storage_sid, **kwargs):
            if unavailable and failure == "pending-unresolved" and storage_sid == "A":
                return None
            return real_recipient(record, storage_sid, **kwargs)

        def create(current, *args, **kwargs):
            if unavailable and failure == "pending-retention" and args[1] == "session-notice":
                raise OSError("fixture duty retention unavailable")
            return real_create(current, *args, **kwargs)

        def begin(current):
            real_begin(current)
            if threading.current_thread() is main_thread:
                ordinary_passes.append(current._active_list_context)

        def discover(current, **kwargs):
            observed = real_discovery(current, **kwargs)
            discoveries.append(observed)
            return observed

        def readiness(root, fd, incarnation, stop):
            workers.append((threading.current_thread(), incarnation, stop))
            started.set()
            real_readiness(root, fd, incarnation, stop)

        def make_context():
            context = context_type()
            context.close = mock.Mock(wraps=context.close)
            contexts.append(context)
            return context

        def resume_message(row, current, **kwargs):
            if row["id"] != message["id"]:
                # A prepared transfer can schedule its existing message duty.
                # Observe it through the real consumer, with native identity
                # still unknown; never fake its completion or submit it again.
                self.assertEqual(no_resend, "pending")
                prepared_messages.append(row["id"])
                ident = {"harness": "claude", "session_id": "B", "pane": "w1:pLive"}
                with mock.patch.object(steward, "_retire_target", return_value=("idle", ident, 0, "")), \
                     mock.patch.object(steward, "_prompt_current_candidate", return_value=(None, "fixture-native-unknown")):
                    real_resume_message(row, current, **kwargs)
                self.assertEqual(current.get(row["id"])["state"], "unknown")
                return
            messages.append(row["id"])
            current.update(row["id"], state="complete", cleanup="complete")

        def reconcile(current, duties, **kwargs):
            read_contexts.append(kwargs["read_context"])
            return real_reconcile(current, duties, **kwargs)

        def snapshot():
            self.assertTrue(started.wait(3), "existing readiness worker started")
            external_passes.append(len(external_passes) + 1)
            active = not legacy and len(external_passes) < 4
            return {"watch_root": self.tmp_root / "watch", "jobs_stamps": {},
                    "watches": (("watch-external", {}),) if active else (),
                    "batches": {"signature": (("batch-external",),) if active else ()}}

        def service_exec(fd, root, current, **kwargs):
            # A replacement was selected: the real exec_service_runner runs its
            # before_exec callback just before execve, which is where the runner
            # joins its readiness worker and closes its settlement context.
            kwargs["before_exec"]()
            self.assertTrue(all(stop.is_set() and not thread.is_alive()
                                for thread, _, stop in workers))
            contexts[-1].close.assert_called_once()
            self.assertTrue(steward._runner_lock_current(store, fd))
            self.assertEqual(kwargs["herdr_session"], "runner-endpoint")
            started.clear()
            return False  # The normal unchanged-service path returns to this runner.

        def receive_exact():
            duty = self.duties()[0]
            text = steward.peer_message._read_pending(duty["observation"]["transfer_ref"])["text"]
            steward.peer_message.receive_peer_message(text, {"harness": "claude", "session_id": "B"})

        def wait(delay):
            nonlocal unavailable
            delays.append(delay)
            self.assertLessEqual(len(delays), 3, "ordinary runner must make progress or honor replacement")
            self.assertEqual(steward._HERDR_SESSION, "runner-endpoint")
            # The same runner holds its actual lock throughout uncertain observation.
            with lock_path.open("r+") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(store.get(message["id"])["state"], "complete")
            if inventory and no_resend == "pending" and len(delays) == 1:
                self.assertTrue(prepared_messages,
                                "notice preparation now reaches its message duty in the first pass")
            if len(delays) <= 2:
                if inventory and legacy:
                    self.assertEqual(observed_path_before,
                                     (failed_path.read_bytes(), real_stat(failed_path).st_mtime_ns))
                if not inventory or legacy or (no_resend and no_resend != "pending"):
                    native.assert_not_called()
                elif historical or no_resend == "pending":
                    # A's lineage is readable during partial inventory: its prepared
                    # transfer may get its one first write, never a second transfer.
                    self.assertLessEqual(native.call_count, 1)
                else:
                    self.assertEqual(native.call_count, 1, "usable notice progresses during partial inventory")
                if not inventory:
                    self.assertEqual(handover._LINEAGE_GRAPH_CACHE, {})
            if historical and len(delays) == 1:
                receive_exact()  # Exact historical receipt settles while authority is unknown.
            if len(delays) == 2:
                if historical:
                    self.assertEqual(pending.read(self.tmp_root, "A", notice["delivery_id"])["state"], "acked")
                unavailable = False  # No ledger bytes, size or mtime change.
            if replace_lock or no_resend and len(delays) == 3:
                lock_path.unlink()  # Private replacement exercises the existing runner exit.
                lock_path.touch()
            elif len(delays) == 3:
                if historical:
                    self.assertFalse(self.duties(), "exact receipt is already settled; only external work remains")
                else:
                    receive_exact()

        try:
            with lock_path.open("w") as lock, self.transport("B") as native, contextlib.ExitStack() as stack:
                for patch in (
                    mock.patch.object(tidy, "read_bytes", side_effect=read),
                    mock.patch.object(Path, "stat", new=stat),
                    mock.patch.object(Path, "lstat", new=lstat),
                    mock.patch.object(Path, "iterdir", new=iterdir),
                    mock.patch.object(handover, "_ledger_names", new=ledger_names),
                    mock.patch.object(Path, "read_text", new=read_text),
                    mock.patch.object(handover, "record_recipient", side_effect=recipient),
                    mock.patch.object(steward.peer_obligations.ObligationStore, "create", new=create),
                    mock.patch.object(steward.peer_obligations.ObligationStore, "begin_read_pass", new=begin),
                    mock.patch.object(steward, "_discover_session_notice_duties", side_effect=discover),
                    mock.patch.object(steward, "_reconcile_obligations", side_effect=reconcile),
                    mock.patch.object(steward, "_runner_readiness_loop", side_effect=readiness),
                    mock.patch.object(steward, "_resume_message_obligation", side_effect=resume_message),
                    patch_split(steward, "_external_obligation_snapshot", side_effect=snapshot),
                    mock.patch.object(steward, "_external_obligation_snapshot_unchanged", return_value=True),
                    mock.patch.object(steward, "_ensure_watch_observers", side_effect=lambda **kw: watch_calls.append(kw)),
                    mock.patch.object(steward.dispatch_batch_obligations, "ensure_observers",
                                      side_effect=lambda **kw: batch_calls.append(kw)),
                    mock.patch.object(steward.dispatch_batch_obligations, "OwnerSettlementReadContext",
                                      side_effect=make_context),
                    mock.patch.object(steward, "_publish_watch_readiness"),
                    mock.patch.object(steward, "_runner_readiness_fds", return_value=[]),
                    mock.patch.object(steward, "_HERDR_SESSION", "runner-endpoint"),
                    mock.patch.object(steward.time, "sleep", side_effect=wait),
                    peer.peer_session_fixture.notices_in_step(steward, self.tmp_root),
                ):
                    stack.enter_context(patch)
                execute = stack.enter_context(mock.patch.object(
                    steward.peer_obligations, "exec_service_runner", side_effect=service_exec))
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.tmp_root, lock_fd=lock.fileno(),
                    service_current="/fixture/current" if service else None)), 0)
                # A prepared, still pending transfer gets its one first write from the
                # message courier (same ref, never a new transfer); every other prepared
                # state stays unsent.
                first_write = (no_resend == "pending" or historical and inventory) and not replace_lock
                self.assertEqual(native.call_count,
                                 1 if first_write else
                                 0 if historical or no_resend or replace_lock else 1)
                self.assertEqual(execute.call_count, len(discoveries) if service else 0)
                self.assertTrue(all(not thread.is_alive() and stop.is_set() for thread, _, stop in workers))
                with lock_path.open("r+") as contender:
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            # Test-only cleanup if the subject aborts; the assertions above still fail.
            for thread, _, stop in workers:
                stop.set()
                thread.join(3)
        self.assertEqual(messages, [message["id"]])
        self.assertEqual(discoveries[:1 if replace_lock else 2], [False] * (1 if replace_lock else 2))
        message_progress = inventory and no_resend == "pending"
        # Preparation and its message checkpoint now happen in the first pass;
        # only a newly received historical ACK changes the second signature.
        expected_delays = [1.0] if replace_lock else [1.0, 1.0 if historical else 1.7]
        self.assertEqual(delays[:len(expected_delays)], expected_delays)
        if message_progress:
            self.assertTrue(prepared_messages)
            # The same prepared transfer: pending, or accepted by its one first write.
            self.assertIn(steward.peer_message._read_pending(ref)["state"], {"pending", "queued"})
        # Each iteration is one full-recovery read pass; the notices are read on a
        # store and a context of their own. Neither may reuse a snapshot or an
        # authority context from an earlier iteration.
        self.assertEqual(len(ordinary_passes), len(discoveries))
        self.assertEqual(len({id(context) for context in ordinary_passes}), len(discoveries))
        self.assertGreaterEqual(len(read_contexts), len(discoveries))
        self.assertLessEqual(len(read_contexts), 2 * len(discoveries))
        self.assertEqual(len({id(context) for context in read_contexts}), len(read_contexts))
        self.assertEqual(len(batch_calls), len(discoveries))
        self.assertEqual(len(watch_calls), min(3, len(discoveries)) if not legacy else 0)
        self.assertEqual(len(workers), len(discoveries) + 1 if service else 1)
        self.assertEqual(len({incarnation for _, incarnation, _ in workers}), 1)
        marker = json.loads((store.root / "readiness-v1/runner.json").read_text())
        self.assertEqual(marker["incarnation"], workers[0][1])
        self.assertEqual(marker["pid"], os.getpid())
        for context in contexts:
            context.close.assert_called_once()
        self.assertEqual(ledger_before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in ledger_before})
        if inventory and not legacy:
            self.assertEqual(observed_path_before,
                             (failed_path.read_bytes(), failed_path.stat().st_mtime_ns),
                             "unrelated failed observations are read-only")
        final = pending.read(self.tmp_root, "A", notice["delivery_id"])
        self.assertEqual(pending.received_ack_identity(final, "A", notice["delivery_id"]), identity)
        if replace_lock or no_resend:
            self.assertEqual(final, notice_before)
            if legacy:
                self.assertFalse(self.duties(), "legacy record is preserved before duty recovery")
            else:
                self.assertTrue(self.duties(), "replacement never settles the retained notice")
        else:
            self.assertEqual(final["state"], "acked")
            self.assertFalse(self.duties())
            self.assertTrue(all(discoveries[2:]))
        print(json.dumps(dict(failure=failure, legacy=legacy, service=service, historical=historical,
            no_resend=no_resend, replace_lock=replace_lock, discovery=discoveries, delays=delays,
            ordinary_passes=len(ordinary_passes), readiness_workers=len(workers),
            external_passes=len(external_passes), ledger_unchanged=True, final_state=final["state"])))

    def test_read_none_among_usable_ledgers(self):
        self.exercise()

    def test_truncated_relation_among_usable_ledgers(self):
        self.exercise("truncated")

    def test_malformed_relation_among_usable_ledgers(self):
        self.exercise("relation")

    def test_directory_stat_failure(self):
        self.exercise("directory-stat")

    def test_one_ledger_stat_failure(self):
        self.exercise("ledger-stat")

    def test_directory_enumeration_failure(self):
        self.exercise("enumeration")

    def test_unknown_discovery_keeps_legacy_notice_without_a_retained_duty(self):
        self.exercise(legacy=True)

    def test_service_replacement_joins_readiness_and_closes_contexts(self):
        self.exercise(service=True)

    def test_replaced_runner_lock_stops_during_unknown_discovery(self):
        self.exercise(replace_lock=True)

    def test_historical_exact_receipt_settles_during_discovery_outage(self):
        self.exercise(historical=True)

    def test_prepared_notice_is_not_resent(self):
        self.exercise(no_resend="pending")

    def test_queued_notice_is_not_resent(self):
        self.exercise(no_resend="queued")

    def test_ambiguous_notice_is_not_resent(self):
        self.exercise(no_resend="unverified")

    def test_missing_prepared_notice_is_not_resent(self):
        self.exercise(no_resend="missing")

    def test_fenced_notice_is_not_resent(self):
        self.exercise(no_resend="fenced")

    def test_pending_directory_stat_keeps_useful_work(self):
        self.exercise("pending-directory-stat")

    def test_pending_record_stat_keeps_useful_work(self):
        self.exercise("pending-record-stat")

    def test_pending_enumeration_keeps_useful_work(self):
        self.exercise("pending-enumeration")

    def test_pending_read_keeps_useful_work(self):
        self.exercise("pending-read")

    def test_pending_parse_keeps_useful_work(self):
        self.exercise("pending-parse")

    def test_null_receipt_keeps_useful_work(self):
        self.exercise("receipt-null")

    def test_list_receipt_keeps_useful_work(self):
        self.exercise("receipt-list")

    def test_string_receipt_keeps_useful_work(self):
        self.exercise("receipt-string")

    def test_scalar_receipt_keeps_useful_work(self):
        self.exercise("receipt-scalar")

    def test_bool_receipt_keeps_useful_work(self):
        self.exercise("receipt-bool")

    def test_partial_legacy_inventory_waits_for_same_bytes_recovery(self):
        self.exercise("pending-read", legacy=True)

    def test_unresolved_legacy_recipient_keeps_existing_wait_and_authority(self):
        self.exercise("pending-unresolved", legacy=True)

    def test_failed_legacy_retention_keeps_existing_owner_until_recovery(self):
        self.exercise("pending-retention", legacy=True)

    def test_partial_inventory_service_replacement_closes_worker_and_context(self):
        self.exercise("pending-read", service=True)

    def test_partial_inventory_replaced_lock_preserves_work(self):
        self.exercise("pending-enumeration", legacy=True, replace_lock=True)

    def test_partial_inventory_historical_receipt_still_settles_exactly(self):
        self.exercise("pending-read", historical=True)

    def test_partial_inventory_prepared_notice_is_not_resent(self):
        self.exercise("pending-read", no_resend="pending")

    def test_partial_inventory_queued_notice_is_not_resent(self):
        self.exercise("pending-read", no_resend="queued")

    def test_partial_inventory_unverified_notice_is_not_resent(self):
        self.exercise("pending-read", no_resend="unverified")

    def test_partial_inventory_missing_notice_is_not_resent(self):
        self.exercise("pending-read", no_resend="missing")

    def test_partial_inventory_fenced_notice_is_not_resent(self):
        self.exercise("pending-read", no_resend="fenced")


class ScannerInventoryObservationTest(peer._TmpRootMixin, unittest.TestCase):
    notice = RunnerDiscoveryObservationTest.notice
    edge = RunnerDiscoveryObservationTest.edge
    store = RunnerDiscoveryObservationTest.store
    duties = RunnerDiscoveryObservationTest.duties

    def setUp(self):
        super().setUp()
        os.environ["AGENT_HOME"] = str(ROOT)
        handover._LINEAGE_GRAPH_CACHE.clear()

    def legacy_notice(self, sid="A"):
        with mock.patch.object(steward.peer_obligations, "retain_session_notice", return_value=False):
            return self.notice(sid=sid, key="inventory-" + sid)

    def snapshot(self, paths):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}

    def test_bad_records_before_and_after_valid_notice_do_not_abort_or_prove_empty(self):
        record = self.legacy_notice()
        seat = self.edge("claude", "A", "B")
        good = pending.record_path(self.tmp_root, "A", record["delivery_id"])
        others = [good.parent / ("delivery-" + key + ".json") for key in ("000", "zzz")]
        for path in others:
            path.write_text(json.dumps(dict(record, delivery_id=path.stem, receipt={})))
        paths = [good, *others, tidy._ledger_path(seat), self.jobs_path]
        before = self.snapshot(paths)
        real_read = Path.read_text
        variants = [dict(record, receipt=body) for body in (None, [], "notice", 1, True)]
        variants += [dict(record, **{key: value}) for key, value in (
            ("receipt", {"kind": "notice"}), ("receipt", {"kind": []}),
            ("state", []), ("state", {}), ("recipient_kind", []),
            ("receipt_digest", "wrong"), (pending.SUBMISSION_FENCE_FIELD, None),
            (pending.SUBMISSION_FENCE_FIELD, []), (pending.COURIER_RETRY_FIELD, []),
            (pending.COURIER_RETRY_FIELD, {"context_digest": []}))]
        variants += [{k: v for k, v in record.items() if k != "receipt"}, [], None, "truncated"]
        for bad_path in others:
            for index, body in enumerate(variants):
                with self.subTest(position=bad_path.name, variant=index):
                    touched = []
                    def read(path, *args, **kwargs):
                        if path in [good, *others]:
                            touched.append(path)
                        if path == bad_path:
                            return '{"receipt":' if body == "truncated" else json.dumps(body)
                        return real_read(path, *args, **kwargs)
                    with mock.patch.object(Path, "read_text", new=read):
                        self.assertFalse(steward._discover_session_notice_duties(self.store()))
                    self.assertEqual(set(touched), set([good, *others]))
                    self.assertEqual(len(self.duties()), 1, "valid legacy notice retained despite other input")
                    self.assertEqual(self.duties()[0]["intent"]["identity"]["delivery_id"], record["delivery_id"])
                    self.assertEqual(before, self.snapshot(paths))
        self.assertTrue(steward._discover_session_notice_duties(self.store()))

    def test_legacy_nonnotice_terminal_and_claim_fields_keep_existing_formats(self):
        record = self.legacy_notice()
        self.edge("claude", "A", "B")
        path = pending.record_path(self.tmp_root, "A", record["delivery_id"])
        real_read = Path.read_text
        cases = [dict(record, receipt=body) for body in ({}, {"kind": "completion"}, {"result": "PASS"})]
        cases += [dict(record, state="acked", receipt=None, claim_authority="deliverer-unproven")]
        cases += [{k: dict(record, receipt={})[k] for k in pending.REQUIRED_FIELDS
                   if k != "claim_authority"}]
        # The current pending format permits these claim fields. Discovery does
        # not invent a stricter schema or use them as native-send authority.
        cases += [dict(record, claim_owner=[], claim_deadline_ns={})]
        before = self.snapshot([path, self.jobs_path])
        for index, body in enumerate(cases):
            with self.subTest(case=index), mock.patch.object(Path, "read_text", new=lambda p,*a,**kw:
                    json.dumps(body) if p == path else real_read(p,*a,**kw)):
                self.assertTrue(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(before, self.snapshot([path, self.jobs_path]))

    def test_partial_enumeration_keeps_already_yielded_usable_candidates(self):
        record = self.legacy_notice()
        self.edge("claude", "A", "B")
        path = pending.record_path(self.tmp_root, "A", record["delivery_id"])
        real_iterdir = Path.iterdir
        def iterdir(directory):
            if directory == path.parent:
                def partial():
                    yield path
                    raise PermissionError("fixture late enumeration failure")
                return partial()
            return real_iterdir(directory)
        with mock.patch.object(Path, "iterdir", new=iterdir):
            self.assertFalse(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)

    def test_registry_failure_keeps_graph_candidates_and_recovers_same_generation(self):
        import dispatch_registry_cache as cache
        record = self.legacy_notice()
        self.edge("claude", "A", "B")
        other = self.legacy_notice("registry-only")
        self.jobs_path.write_text("now\trunning\t/w\t/w\tfixture\tattempt_id=fixture,parent_sid=registry-only,parent_harness=claude\n")
        paths = [self.jobs_path, pending.record_path(self.tmp_root, "A", record["delivery_id"]),
                 pending.record_path(self.tmp_root, "registry-only", other["delivery_id"])]
        before = self.snapshot(paths)
        real_stat = Path.stat
        def stat(path, *a, **kw):
            if path == self.jobs_path:
                raise PermissionError("fixture registry stat")
            return real_stat(path, *a, **kw)
        cache.clear_cache()
        with mock.patch.object(Path, "stat", new=stat):
            self.assertFalse(steward._discover_session_notice_duties(self.store()))
        self.assertTrue(steward._discover_session_notice_duties(self.store()))
        self.assertEqual({d["intent"]["identity"]["storage_sid"] for d in self.duties()}, {"A", "registry-only"})
        self.assertEqual(before, self.snapshot(paths))

    def test_partial_registry_text_preserves_usable_rows(self):
        record = self.legacy_notice("registry-only")
        row = b"now\trunning\t/w\t/w\tfixture\tattempt_id=fixture,parent_sid=registry-only,parent_harness=claude\n"
        for suffix in (b"partial", b"bad\n", b"\xff\n"):
            with self.subTest(suffix=suffix):
                self.jobs_path.write_bytes(row + suffix)
                before = self.snapshot([self.jobs_path])
                self.assertFalse(steward._discover_session_notice_duties(self.store()))
                self.assertEqual(len(self.duties()), 1)
                self.assertEqual(before, self.snapshot([self.jobs_path]))

    def test_absent_registry_does_not_block_valid_route_free_notice(self):
        self.legacy_notice()
        self.edge("claude", "A", "B")
        self.jobs_path.unlink()
        self.assertTrue(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)

    def test_real_unresolved_lineage_is_distinct_from_absent_notice(self):
        record = self.legacy_notice()
        self.edge("claude", "A", "B")
        self.edge("claude", "A", "C")
        self.assertEqual(handover.chain_end("claude", "A")[1], "unresolved")
        path = pending.record_path(self.tmp_root, "A", record["delivery_id"])
        before = self.snapshot([path, self.jobs_path])
        self.assertFalse(steward._discover_session_notice_duties(self.store()))
        self.assertFalse(self.duties())
        self.assertEqual(before, self.snapshot([path, self.jobs_path]))

    def test_retention_recheck_cannot_drop_newly_unresolved_authority(self):
        record = self.legacy_notice()
        self.edge("claude", "A", "B")
        path = pending.record_path(self.tmp_root, "A", record["delivery_id"])
        before = self.snapshot([path, self.jobs_path])
        retain = steward.peer_obligations.retain_session_notice
        fork = tidy.state_root() / "sessions" / "retention-race.jsonl"
        def retain_after_fork(*args, **kwargs):
            # Discovery resolved A already; change the real ledger before the
            # retention effect rechecks it, rather than intercepting an old reader.
            fork.write_text(json.dumps(dict(event="succession", source="tidy-clear",
                harness="claude", sid="C", **{"from": "A"})) + "\n")
            return retain(*args, **kwargs)
        with mock.patch.object(steward.peer_obligations, "retain_session_notice",
                               side_effect=retain_after_fork) as retained:
            self.assertFalse(steward._discover_session_notice_duties(self.store()))
        retained.assert_called_once()
        self.assertFalse(self.duties())
        self.assertEqual(before, self.snapshot([path, self.jobs_path]))
        fork.unlink()  # Retire only the fixture's injected competing edge.
        self.assertTrue(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)

    def test_registry_read_failure_still_retains_route_free_candidates(self):
        import dispatch_registry_cache as cache
        self.legacy_notice()
        self.edge("claude", "A", "B")
        cache.clear_cache()
        with mock.patch.object(cache, "_stable_read", side_effect=OSError("fixture registry read")):
            self.assertFalse(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)
        self.assertTrue(steward._discover_session_notice_duties(self.store()))

    def test_missing_record_during_stat_or_read_is_ordinary_absence(self):
        record = self.legacy_notice()
        self.edge("claude", "A", "B")
        path = pending.record_path(self.tmp_root, "A", record["delivery_id"])
        before = self.snapshot([path, self.jobs_path])
        real_stat, real_read = Path.stat, Path.read_text
        for operation, original in (("stat", real_stat), ("read_text", real_read)):
            with self.subTest(operation=operation):
                def missing(p, *a, **kw):
                    if p == path:
                        raise FileNotFoundError("fixture concurrent removal")
                    return original(p, *a, **kw)
                with mock.patch.object(Path, operation, new=missing):
                    self.assertTrue(steward._discover_session_notice_duties(self.store()))
                self.assertFalse(self.duties())
        self.assertEqual(before, self.snapshot([path, self.jobs_path]))
        self.assertTrue(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)

    def test_nonfiles_and_empty_record_are_partial_without_losing_valid_notice(self):
        record = self.legacy_notice()
        self.edge("claude", "A", "B")
        path = pending.record_path(self.tmp_root, "A", record["delivery_id"])
        bad = path.parent/"delivery-000.json"
        bad.mkdir()
        self.assertFalse(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)
        bad.rmdir()
        bad.touch()  # Empty JSON is unavailable, whereas an empty directory is healthy.
        self.assertFalse(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)
        bad.unlink()
        tidy._append_ledger_entry(tidy.Seat("pane", "not-directory"),
                                 dict(event="start", harness="claude", sid="not-directory"))
        pending.record_directory(self.tmp_root, "not-directory").touch()
        self.assertFalse(steward._discover_session_notice_duties(self.store()))
        self.assertEqual(len(self.duties()), 1)

    def test_healthy_missing_and_empty_pending_inventory_normally_exit(self):
        store = self.store()
        tidy._append_ledger_entry(tidy.Seat("pane", "empty"), dict(event="start", harness="claude", sid="empty"))
        directory = pending.record_directory(self.tmp_root, "empty")
        for present in (False, True):
            if present:
                directory.mkdir(parents=True)
            with self.subTest(present=present), contextlib.ExitStack() as stack:
                for patch in (mock.patch.object(steward, "_runner_readiness_loop"),
                        patch_split(steward, "_external_obligation_snapshot", return_value={}),
                        mock.patch.object(steward, "_external_obligation_signature", return_value=()),
                        mock.patch.object(steward, "_external_obligation_snapshot_unchanged", return_value=True),
                        mock.patch.object(steward, "_reconcile_external_obligations"),
                        mock.patch.object(steward, "_publish_watch_readiness")):
                    stack.enter_context(patch)
                sleep = stack.enter_context(mock.patch.object(steward.time, "sleep"))
                self.assertTrue(steward._discover_session_notice_duties(store))
                with (store.root/steward.peer_obligations.RUNNER_LOCK_NAME).open("w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.assertEqual(steward.cmd_obligation_runner(SimpleNamespace(
                        state_root=self.tmp_root, lock_fd=lock.fileno())), 0)
                sleep.assert_not_called()


def forget_recipients():
    """What an earlier test read of who goes to whom says nothing in this one."""
    if hasattr(steward, "_MESSAGE_RECIPIENTS"):
        steward._MESSAGE_RECIPIENTS.update(facts=(), since=-math.inf, records={}, rows={})


class RunnerRestTest(peer._TmpRootMixin, unittest.TestCase):
    """The rest between passes: as long as the pass took, cut into only by what a wake is about.

    The loop, store, wake pipe and `select` are real. A long pass is one that moves the
    runner's clock; the sessions running now are the fixture's own list."""

    class Stop(BaseException):
        """Ends the loop from inside; the loop's own handlers catch only `Exception`."""

    def setUp(self):
        super().setUp()
        os.environ["AGENT_HOME"] = str(ROOT)
        self.store = steward.peer_obligations.ObligationStore(self.tmp_root)
        forget_recipients()
        self.old = self.duty("message-old", "message", {"ref": "0" * 32})
        self.passes, self.rests, self.ran, self.published = [], [], [], []
        self.running = []
        self.resting = threading.Event()

    def duty(self, duty_id, kind, intent):
        # A second store, as another process has: only the record and the wake reach the runner.
        return steward.peer_obligations.ObligationStore(self.tmp_root).create(
            duty_id, kind, {"harness": "claude", "session_id": "sid-" + duty_id}, intent)

    def message(self, session, *, state="pending", refs=()):
        _text, ref = steward.peer_message.prepare_peer_message(
            f"{state} for {session}", {"harness": "claude", "session_id": "sid-sender", "name": "sender"},
            {"harness": "claude", "session_id": session, "name": session}, defer=True, refs=refs)
        row = steward.peer_message._read_pending(ref)
        if state != "pending":
            steward.peer_message._save_pending(dict(row, state=state))
        return self.duty("message-" + ref, "message", {"ref": ref})["id"]

    def completion(self, name, parent_harness, *, closed=False, **more):
        """A registered duty over one real registry row; ``self.close(name)`` ends its attempt."""
        from harness_capabilities import parent_completion
        attempt, carrier = "att-" + name, parent_completion(parent_harness)["carrier"]
        metadata = {
            "attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "attempt_id": attempt,
            "parent_attempt_id": "att-parent", "worker_type": "stage", "harness": "codex",
            "parent_sid": "sid-parent-" + name, "parent_harness": parent_harness,
            "parent_completion_delivery": carrier, "route_id": "rt-" + "a" * 16,
            "route_hash": "sha256:" + "a" * 64, "route_node": "execute",
            "artifact_root": str(self.tmp_root / "artifacts"), **more}
        with self.jobs_path.open("a", encoding="utf-8") as jobs:
            jobs.write(f"2026-12-23T00:00:00Z\topen\t{self.tmp_root}\t{self.tmp_root}\texecute\t"
                       + ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n")
        if closed:
            self.close(name)
        return steward.peer_obligations.ObligationStore(self.tmp_root).create(
            "registered-batch-" + name, "registered-batch",
            {"jobs": str(self.jobs_path), "attempt_id": attempt, "harness": parent_harness,
             "session_id": "sid-parent-" + name, "server": "default"}, {"carrier": carrier})["id"]

    def close(self, name):
        """What every close of an attempt does: the terminal row, then its completion record."""
        import dispatch_completion_join as join
        import dispatch_contract as contract
        self.assertTrue(contract.close_attempt_row(self.jobs_path, "att-" + name, "fixture-complete"))
        self.assertIsNotNone(join.materialize_after_terminal_close(self.jobs_path, "att-" + name))

    def run_loop(self, *, took, on_rest, during_pass=None, on_duty=None, watch_waits=False,
                 watched=None, rest_cap=4.0, wake_every=None, real_messages=False):
        """Run the real loop until a hook raises `Stop`. ``took``: how long each pass is, or a
        function of its number.

        ``watched``: the native agent every armed watch reads; its publishing and waiting are
        then the real ones. ``wake_every``: a wake comes each so many seconds (`math.inf`: none
        does), and the runner's clock goes on by them instead of the test waiting.
        ``real_messages``: messages go to their own consumer, and the time of day goes on too."""
        clock = self.clock = SimpleNamespace(offset=0.0)
        real_select, consumer = steward.select.select, steward._resume_message_obligation

        class Clock:
            def __getattr__(self, name):
                return getattr(time, name)

            def monotonic(self):
                return time.monotonic() + clock.offset

            def time(self):
                return time.time() + (clock.offset if real_messages else 0.0)

            def time_ns(self):
                return int(self.time() * 1e9)

        def message(duty, store, **kwargs):
            said = consumer(duty, store, **kwargs)
            resume(duty, store)
            return said

        def discover(_store, **_kw):
            self.passes.append(time.monotonic())
            return True

        def maintain(_store):
            clock.offset += took(len(self.passes)) if callable(took) else took
            if during_pass:
                during_pass()

        def wait(fds, write, other, timeout):
            self.rests.append(timeout)
            self.resting.set()
            on_rest(len(self.rests), timeout)
            if wake_every is not None:
                clock.offset += min(wake_every, timeout)
                if wake_every <= timeout:
                    steward.shared_readiness.wake_runner(self.store.root)
                return real_select(fds, write, other, 0)
            # A wake that never comes fails the assertions, not the suite's time limit.
            return real_select(fds, write, other, min(timeout, rest_cap))

        def resume(duty, _store, **_kw):
            self.ran.append(duty["id"])
            return on_duty(duty["id"], time.monotonic()) if on_duty else None

        def notices(duties, _store, **_kw):
            for duty in duties:
                resume(duty, _store)

        lock_path = self.store.root / steward.peer_obligations.RUNNER_LOCK_NAME
        with lock_path.open("w") as lock, contextlib.ExitStack() as stack:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for patch in (
                mock.patch.object(steward, "__name__", "__main__"),  # the running script owns the pipe
                mock.patch.object(steward, "time", Clock()),
                mock.patch.object(steward, "select", SimpleNamespace(**{**vars(select), "select": wait})),
                mock.patch.object(steward, "_runner_readiness_loop"),
                mock.patch.object(steward, "_steward_check_module"),
                mock.patch.object(steward, "_discover_session_notice_duties", side_effect=discover),
                mock.patch.object(steward, "_pass_native_sessions", side_effect=lambda _context: self.running),
                mock.patch.object(steward, "_resume_message_obligation",
                                  side_effect=message if real_messages else resume),
                *((mock.patch.object(steward.peer_obligations, "time", Clock()),) if real_messages else ()),
                mock.patch.object(steward, "_resume_registered_obligation", side_effect=resume),
                mock.patch.object(steward, "_publish_run_states"),
                mock.patch.object(steward, "_resume_session_notice_obligations", side_effect=notices),
                mock.patch.object(steward, "_reconcile_external_obligations"),
                *((mock.patch.object(steward, "native_agent",
                                     side_effect=lambda *_a, **_kw: {"result": {"agent": dict(watched)}}),)
                  if watched else
                  (mock.patch.object(steward, "_watch_readiness_pending", return_value=watch_waits),
                   mock.patch.object(steward, "_publish_watch_readiness",
                                     side_effect=lambda *_a, **_kw: self.published.append(len(self.passes))))),
                mock.patch.object(steward, "_runner_maintenance_pass", side_effect=maintain),
            ):
                stack.enter_context(patch)
            with self.assertRaises(self.Stop):
                steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.tmp_root, lock_fd=lock.fileno(), service_current=None))

    def stop_after(self, count):
        def on_rest(number, _timeout):
            if number > count:
                raise self.Stop
        return on_rest

    def test_a_duty_made_while_the_runner_rests_runs_within_a_second(self):
        for kind in ("message", "session-notice"):
            with self.subTest(kind=kind):
                self.passes, self.rests, self.ran, self.published = [], [], [], []
                self.resting = threading.Event()
                made, seen = [], []
                duty_id = kind + "-made-while-resting"

                def produce():
                    self.resting.wait(20)
                    made.append(time.monotonic())
                    self.duty(duty_id, kind, {"ref": "1" * 32})

                def on_duty(ran, at):
                    if ran == duty_id:
                        seen.append(at)

                producer = threading.Thread(target=produce)
                producer.start()
                def on_rest(number, _timeout):
                    if number > 1:
                        while not seen and time.monotonic() - made[0] < 10:
                            time.sleep(0.01)   # a notice goes by its own process, not by the wake
                        raise self.Stop

                self.run_loop(took=40.0, on_rest=on_rest, on_duty=on_duty)
                producer.join(5)
                self.assertEqual(self.rests[0], 30.0, "a long pass earns the longest rest")
                self.assertEqual(len(seen), 1)
                self.assertLess(seen[0] - made[0], 1.0)
                self.assertEqual(len(self.passes), 1, "the wake ran the new duty, not a whole pass")
                self.assertEqual(self.ran.count(self.old["id"]), 1,
                                 "a duty whose recipient cannot take it waits for the next pass")
                self.assertEqual(self.published, [1, 1], "a wake asks the armed watches again")
                self.assertGreater(self.rests[1], 28.0, "the rest goes on after the wake")

    def test_a_duty_made_during_a_long_pass_does_not_cost_the_rest_after_it(self):
        made = []

        def during_pass():
            made.append(self.duty("message-made-in-pass", "message", {"ref": "2" * 32})["id"])

        self.run_loop(took=40.0, during_pass=during_pass, on_rest=self.stop_after(1))
        self.assertEqual(self.ran.count(made[0]), 1)
        self.assertEqual(len(self.passes), 1)
        self.assertGreater(self.rests[1], 28.0)

    def test_a_wake_runs_the_waiting_message_of_a_session_that_runs_now(self):
        waiting, gone = self.message("sid-running"), self.message("sid-gone")
        taken = self.message("sid-running", state="queued")
        batch = self.duty("registered-batch-old", "registered-batch", {"carrier": "fixture"})["id"]
        self.running = [{"harness": "claude", "sid": "sid-running"}]

        def on_rest(number, _timeout):
            if number == 1:
                self.ran.clear()
                self.assertTrue(steward.shared_readiness.wake_runner(self.store.root))
            else:
                raise self.Stop

        self.run_loop(took=40.0, on_rest=on_rest)
        self.assertEqual(self.ran, [waiting], (gone, taken, batch))
        # A table that cannot be read says nothing about who is gone: every waiting message is asked.
        self.passes, self.rests, self.running = [], [], None
        self.run_loop(took=40.0, on_rest=on_rest)
        self.assertEqual(sorted(self.ran), sorted([waiting, gone]))

    def test_the_rest_follows_the_pass_and_a_waiting_watch_shortens_it(self):
        for took, watch_waits, expected in ((12.0, False, 12.0), (100.0, False, 30.0),
                                            (0.0, False, 1.0), (40.0, True, 5.0)):
            with self.subTest(took=took, watch_waits=watch_waits):
                self.passes, self.rests = [], []
                self.run_loop(took=took, on_rest=self.stop_after(0), watch_waits=watch_waits)
                self.assertGreaterEqual(self.rests[0], expected)
                self.assertLess(self.rests[0], expected + 5.0)

    def armed_watch(self):
        """One armed watch of this very process: ``(arm, paths, the agent it reads)``."""
        start = str(steward.process_start_ticks(os.getpid()))
        namespace = os.readlink("/proc/self/ns/pid")
        arm = {"watch_id": "w" * 24, "observer_protocol": 3, "server": "default", "target": "sid-target",
               "initial_state": "working", "until": [],
               "steward": {"harness": "claude", "session_id": "sid-steward", "project": "p"},
               "agent": {"harness": "claude", "session_id": "sid-target", "pane": "w1:p9",
                         "pid": os.getpid(), "pid_start": start, "pid_namespace": namespace}}
        paths = steward._watch_paths(arm["watch_id"], steward._watch_root())
        self.assertTrue(paths.arm.is_relative_to(self.tmp_root))
        steward._write_json_atomic(paths.arm, arm)
        target = {"agent": "claude", "agent_session": {"value": "sid-target"}, "pane_id": "w1:p9",
                  "pid": os.getpid(), "pid_start": start, "pid_namespace": namespace,
                  "agent_status": "working"}
        return arm, paths, target

    def test_a_watch_result_a_wake_loads_ends_the_rest_as_soon_as_one_a_pass_loads(self):
        _arm, paths, target = self.armed_watch()

        def on_rest(number, _timeout):
            if number == 3:
                raise self.Stop
            target["agent_status"] = "idle"  # its turn ends while the runner rests
            self.assertTrue(steward.shared_readiness.wake_runner(self.store.root))

        self.run_loop(took=40.0, on_rest=on_rest, watched=target)
        native = steward._read_json(paths.observation)["native_wait"]
        self.assertEqual((native["state"], native["agent_state"], paths.receipt.exists()),
                         ("result", "idle", False))
        self.assertEqual(self.rests[0], 30.0)
        self.assertLessEqual(self.rests[1], 5.0)
        self.assertLess(self.rests[2], self.rests[1], "a later wake does not start the five seconds again")

    def test_a_completion_recorded_while_the_runner_rests_runs_within_a_second(self):
        # OpenCode parents, and Claude ones whose hook is gone, have no other carrier.
        ended = self.completion("ended", "opencode")
        running = self.completion("running", "opencode")
        asked = self.completion("asked", "claude", closed=True)
        made, seen = [], []

        def on_rest(number, _timeout):
            if number > 1:
                raise self.Stop
            self.assertEqual({ended, running, asked} - set(self.ran), set(), "the pass ran all three")
            self.ran.clear()
            self.close("ended")
            made.append(time.monotonic())

        def on_duty(ran, at):
            if made and ran == ended:
                seen.append(at)

        self.run_loop(took=40.0, on_rest=on_rest, on_duty=on_duty)
        self.assertEqual(self.ran, [ended], "only the attempt that ended since the pass")
        self.assertLess(seen[0] - made[0], 1.0)
        self.assertEqual(len(self.passes), 1)
        self.assertGreater(self.rests[1], 28.0)

    def test_every_wake_asks_the_notices_again(self):
        for took, passes in ((0.0, 2), (40.0, 1)):   # it starts a pass, or is answered in the rest
            with self.subTest(took=took):
                self.passes, self.rests, asked = [], [], []

                def on_rest(number, _timeout):
                    if number == 1:
                        self.assertEqual(asked, [])
                        if not took:   # past the rest a short pass earns
                            time.sleep(time.monotonic() - self.passes[0] + 0.2)
                        self.assertTrue(steward.shared_readiness.wake_runner(self.store.root))
                    else:
                        raise self.Stop

                def notices(_state_root, wake_fd):
                    while wake := os.read(wake_fd, 1):   # nothing more once the runner has ended
                        asked.append(wake)

                with mock.patch.object(steward, "_runner_notice_loop", side_effect=notices):
                    self.run_loop(took=took, on_rest=on_rest, rest_cap=60.0)
                self.assertEqual(len(asked), 1)
                self.assertEqual(len(self.passes), passes)

    def test_after_a_short_pass_a_wake_starts_the_next_pass(self):
        def on_rest(number, _timeout):
            if len(self.passes) > 1:
                raise self.Stop
            if number == 1:
                self.assertTrue(steward.shared_readiness.wake_runner(self.store.root))

        self.run_loop(took=0.0, on_rest=on_rest, rest_cap=60.0)
        self.assertEqual(len(self.passes), 2)
        self.assertLess(self.passes[1] - self.passes[0], 10.0)

    def pass_gaps(self, count, *, took=6.0, wake_every=1.0, at_rest=None, in_pass=None, **options):
        """The seconds between ``count`` + 1 passes; ``at_rest(passes, seconds)`` runs at each
        select of a rest, that many seconds after its pass ended, and ``in_pass(passes)`` as a pass
        ends, after all it settles."""
        begun, ended = [], []

        def during_pass():
            now = time.monotonic() + self.clock.offset
            begun.append(now - (took(len(self.passes)) if callable(took) else took))
            ended.append(now)
            if in_pass:
                in_pass(len(self.passes))

        def on_rest(_number, _timeout):
            if len(self.passes) > count:
                raise self.Stop
            if at_rest:
                at_rest(len(self.passes), time.monotonic() + self.clock.offset - ended[-1])

        self.store.update(self.old["id"], state="complete", delivery="not-required", cleanup="complete")
        self.duty("steward-check-open", "steward-check", {})   # the runner goes on while something is open
        self.passes, self.rests = [], []
        self.run_loop(took=took, on_rest=on_rest, during_pass=during_pass, wake_every=wake_every, **options)
        return [later - earlier for earlier, later in zip(begun, begun[1:])]

    def test_a_pass_that_changed_nothing_earns_three_times_its_length_while_wakes_come(self):
        first, second, third = self.pass_gaps(3)
        self.assertAlmostEqual(first, 12.0, delta=1.5)   # what the first pass found was new
        for gap in (second, third):
            self.assertGreater(gap, 23.0)
            self.assertLess(gap, 27.0)
        self.assertAlmostEqual(self.pass_gaps(2, took=20.0)[1], 50.0, delta=2.0)   # the longest rest stays

    def test_what_waits_for_a_session_not_here_is_never_tried_more_than_a_minute_apart(self):
        waiting, question = self.message("sid-gone"), self.completion("asks", "claude")
        self.running = [{"harness": "claude", "sid": "sid-parent-asks"}]
        for name, took, passes, held in (
                ("short", 1.0, 45, None), ("usual", 4.7, 16, None), ("long", 9.0, 12, None),
                ("a question its session could not take yet", 11.0, 12, steward._HELD_HERE),
                ("the same, and longer", 25.0, 6, steward._HELD_HERE),
                ("some much longer than the last one", lambda number: 14.0 if number % 4 == 0 else 3.0, 20, None),
                ("the same with a question", lambda number: 19.0 if number % 3 == 0 else 7.0, 14, steward._HELD_HERE)):
            with self.subTest(name):
                forget_recipients()
                tries = []

                def on_duty(ran, at):
                    if ran == waiting:
                        tries.append(at + self.clock.offset)
                    return held if ran == question else None

                self.pass_gaps(passes, took=took, on_duty=on_duty)
                apart = [later - earlier for earlier, later in zip(tries, tries[1:])]
                self.assertGreater(len(apart), 1)
                self.assertLessEqual(max(apart), 60.1)
                self.assertGreater(max(apart), 30.0, "and not much sooner")

    def test_an_hour_and_thirty_days_have_their_moment_however_long_a_pass_becomes(self):
        """The sender is told, and the letter closes, by the first pass after the moment: as when every
        pass looked at every letter. The moments here come right after a look (at 0.5 and 6.6 seconds of short passes, at 22.6
        of long ones), when the next minute of looks is the furthest away."""
        self.enterContext(mock.patch.object(steward.peer_obligations, "ensure_normal_runner", return_value=True))
        self.enterContext(mock.patch("peer_steward_native.native_gone", return_value=True))
        question, peer_message = self.completion("asks", "claude"), steward.peer_message
        self.running = [{"harness": "claude", "sid": "sid-parent-asks"}]
        passes = (("eleven seconds", lambda _number: 11.0),
                  ("three, and once twenty-two", lambda number: 22.0 if number == 8 else 3.0),
                  ("three, and every fourth twenty-nine", lambda number: 3.0 if number % 4 else 29.0))
        for (name, took), in_seconds, month in (
                (one, seconds, month) for one in passes for seconds in (0.5, 6.6, 22.6, 42.5) for month in (False, True)):
            with self.subTest(passes=name, in_seconds=in_seconds, month=month):
                forget_recipients()
                _text, ref = peer_message.prepare_peer_message(
                    f"a letter {name} {in_seconds} {month}", {"harness": "claude", "session_id": "sid-sender", "name": "s"},
                    {"harness": "claude", "session_id": "sid-gone", "name": "gone"}, defer=True)
                message = steward._schedule_message_obligation(peer_message._read_pending(ref), "gone")["id"]
                moment = time.time() + in_seconds
                age = 30 * 86400.0 if month else 3600.0
                peer_message._save_pending(dict(peer_message._read_pending(ref), created=moment - age))
                if month:
                    self.store._write_record(self.store._record_path(message), dict(
                        self.store.get(message), accepted_at=moment - age))
                happened = []

                def look(*_args):
                    done = (self.store.get(message)["state"] == "cancelled" if month
                            else self.store.get("delay-" + ref) is not None)
                    if done and not happened:
                        happened.append(time.time() + self.clock.offset)

                def on_duty(ran, _at):
                    look()
                    return steward._HELD_HERE if ran == question else None

                def at_rest(_passes, _seconds):
                    look()
                    if happened or time.time() + self.clock.offset > moment + 200.0:
                        raise self.Stop

                self.pass_gaps(100, took=took, on_duty=on_duty, at_rest=at_rest, real_messages=True)
                self.assertTrue(happened)
                self.assertGreaterEqual(happened[0], moment)
                self.assertLess(happened[0] - moment, 60.0)
                for open_one in self.store.list(kinds={"message"}):
                    self.store.update(open_one["id"], state="complete", delivery="not-required", cleanup="complete")

    def test_only_what_is_still_open_ends_a_rest(self):
        """A message found unknown is tried again after a second, then two; its receipt may close it first."""
        unknown = self.duty("message-unknown", "message", {"ref": "4" * 32})["id"]
        self.store.update(unknown, state="unknown", observation={"reason": "target-name-not-found"})
        self.assertAlmostEqual(self.pass_gaps(2)[1], 12.0, delta=1.5)

        def receipt(passes):
            if passes == 1:
                self.store.update(unknown, state="complete", delivery="received", cleanup="complete")

        self.store.update(unknown, state="unknown", observation={"reason": "target-pane-unresolved"})
        self.assertGreater(self.pass_gaps(3, in_pass=receipt)[-1], 23.0)

    def test_what_a_session_here_could_not_take_keeps_the_shorter_rest(self):
        question = self.completion("asks", "claude")
        self.running = [{"harness": "claude", "sid": "sid-parent-asks"}]
        held = steward._HELD_HERE
        self.assertAlmostEqual(
            self.pass_gaps(2, on_duty=lambda ran, _at: held if ran == question else None)[1], 12.0, delta=1.5)
        self.assertGreater(self.pass_gaps(2)[1], 23.0, "nothing waits for it")

    def test_what_only_a_pass_starts_begins_one_as_soon_as_before(self):
        """An execution, a row, a question for a running job's parent, a window's first input, a retire."""
        import dispatch_pending_delivery as pending_delivery
        process = subprocess.Popen(["sleep", "600"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.completion("runs", "opencode", pid=str(process.pid),
                        pid_start=str(steward.process_start_ticks(process.pid)))
        self.running = [{"harness": "opencode", "sid": "sid-parent-runs"}]

        def row():
            with self.jobs_path.open("a", encoding="utf-8") as jobs:
                jobs.write(f"2026-12-30T00:00:00Z\topen\t{self.tmp_root}\t{self.tmp_root}\tother\tattempt_id=att-other\n")

        def question():
            path = pending_delivery.record_directory(self.tmp_root, "sid-parent-runs")
            path.mkdir(parents=True, exist_ok=True)
            (path / "delivery-question.json").write_text("{}", encoding="utf-8")

        for name, happens in (("question", question), ("row", row), ("execution ends", process.kill),
                              ("new duty", lambda: self.message("sid-new-and-gone"))):
            with self.subTest(name):
                done = []

                def at_rest(passes, seconds):
                    if passes == 2 and seconds > 8.5 and not done:   # past the pass's own six seconds
                        done.append(seconds)
                        happens()
                        if happens == process.kill:
                            process.wait()

                gaps = self.pass_gaps(2, at_rest=at_rest, wake_every=math.inf if name == "row" else 1.0)
                if name == "row":   # nobody wakes it: the rest is over by itself, as before
                    self.assertLess(gaps[1], 6.0 + 6.0 + 1.0)
                else:
                    self.assertTrue(done)
                    self.assertLess(gaps[1], 6.0 + done[0] + 2.5)
        ends = subprocess.Popen(["sleep", "600"])
        self.addCleanup(ends.wait)
        self.addCleanup(ends.kill)
        self.completion("ends-in-pass", "opencode", pid=str(ends.pid),
                        pid_start=str(steward.process_start_ticks(ends.pid)))

        def in_pass(passes):
            if passes == 2:
                ends.kill()
                ends.wait()

        with self.subTest("ended while the pass was on, past its settling"):
            self.assertAlmostEqual(self.pass_gaps(2, in_pass=in_pass)[1], 12.0, delta=1.5)
        _text, held = steward.peer_message.prepare_peer_message(
            "behind an interrupted turn", {"harness": "claude", "session_id": "sid-sender", "name": "sender"},
            {"harness": "codex", "session_id": "sid-codex", "name": "codex"}, defer=True)
        steward.peer_message._save_pending(dict(
            steward.peer_message._read_pending(held), state="queued", receipt="native-queue-held-interrupted:draft"))
        self.running = [*self.running, {"harness": "codex", "sid": "sid-codex"}]
        for duty_id, kind, intent in (("message-first-input", "message", {"ref": "3" * 32}),
                                      ("message-" + held, "message", {"ref": held}),
                                      ("retire-old", "retire", {"phase": "waiting"})):
            with self.subTest(duty_id), mock.patch.object(steward, "_resume_retire_obligation"):
                self.duty(duty_id, kind, intent)
                self.assertAlmostEqual(self.pass_gaps(2)[1], 12.0, delta=1.5)
                self.store.update(duty_id, state="complete", delivery="not-required", cleanup="complete")
        with self.subTest("what follows a retire's end"):
            self.store.update("retire-old", result="normal-exit")
            self.assertAlmostEqual(self.pass_gaps(2)[1], 12.0, delta=1.5)
            self.store.update("retire-old", observation={"terminal_followup": "complete"})
            self.assertGreater(self.pass_gaps(2)[1], 23.0)

    def test_what_waits_for_nobody_here_does_not_keep_the_shorter_rest(self):
        """The end of a job whose parent is gone, which no pass can move, and a message whose window never opened."""
        self.completion("left-over", "codex", closed=True)
        self.assertGreater(self.pass_gaps(2)[1], 23.0)
        self.running = [{"harness": "codex", "sid": "sid-parent-left-over"}]
        self.assertAlmostEqual(self.pass_gaps(2)[1], 12.0, delta=1.5)   # its parent is here to be told
        self.running = []
        unopened = self.duty("message-unopened", "message", {"ref": "5" * 32})["id"]
        self.assertAlmostEqual(self.pass_gaps(2)[1], 12.0, delta=1.5)   # its window may be opening
        self.store._write_record(self.store._record_path(unopened), dict(
            self.store.get(unopened), accepted_at=time.time() - 3600.0))
        self.assertGreater(self.pass_gaps(2)[1], 23.0)

    def test_a_long_rest_looks_by_itself_when_the_wakes_stop(self):
        self.completion("runs", "opencode")
        self.running = [{"harness": "opencode", "sid": "sid-parent-runs"}]
        woken = []

        def at_rest(passes, seconds):
            if passes == 2 and not woken:
                woken.append(len(self.rests))
                steward.shared_readiness.wake_runner(self.store.root)   # one, and no other
            elif passes == 2 and seconds > 8.0 and len(woken) == 1:
                woken.append(seconds)
                self.close("runs")

        gaps = self.pass_gaps(2, at_rest=at_rest, wake_every=math.inf)
        self.assertEqual(len(woken), 2)
        self.assertLess(gaps[1], 6.0 + woken[1] + 2.5)
        self.assertLessEqual(max(self.rests[woken[0] + 1:-1]), 6.0)

    def test_a_waiting_watch_is_asked_again_only_once_something_came_up(self):
        """Its result waits on bound work: the runner's own look sees that work end, and answers nothing till then."""
        self.completion("runs", "opencode")
        self.running = [{"harness": "opencode", "sid": "sid-parent-runs"}]
        asked, ended = [], []

        def at_rest(passes, seconds):
            if passes == 2 and not ended:
                asked.append(self.published.count(2))
                if seconds > 8.0:
                    ended.append(seconds)
                    self.close("runs")

        gaps = self.pass_gaps(2, at_rest=at_rest, wake_every=math.inf, watch_waits=True)
        self.assertGreater(len(asked), 3, "it looks by itself")
        self.assertEqual(set(asked), {1}, "the pass asked, and no look did")
        self.assertLess(gaps[1], 6.0 + ended[0] + 2.5)

    def test_a_wake_tries_what_waits_for_a_window_that_opened_or_a_seat_that_went_on(self):
        import dispatch_recipient_inbox as inbox
        reopened, moved = self.message("sid-reopened"), self.message(
            "sid-before", refs=["peer-request:rq-000001:1:request"])
        ended = self.completion("reopened", "opencode", closed=True)
        self.running = [{"harness": "claude", "sid": "sid-after"}]

        def reopen():
            self.running = [*self.running, {"harness": "claude", "sid": "sid-reopened"}]

        def go_on():
            peer.SessionNoticeIntegrationCorrectionTest.edge(self, "claude", "sid-before", "sid-after")
            inbox.bump_edge_generation(self.tmp_root)

        for happens, expected in ((reopen, [reopened]), (go_on, [reopened, moved])):
            with self.subTest(happens.__name__):
                self.rests, made, seen = [], [], []

                def on_rest(number, _timeout):
                    if number == 1:
                        self.assertEqual({reopened, moved, ended} - set(self.ran), set(), "the pass tried them")
                        self.ran.clear()
                        happens()
                        made.append(time.monotonic())
                        steward.shared_readiness.wake_runner(self.store.root)
                    else:
                        raise self.Stop

                self.run_loop(took=40.0, on_rest=on_rest, on_duty=lambda _ran, at: seen.append(at))
                self.assertEqual(sorted(self.ran), sorted(expected))
                self.assertLess(seen[-1] - made[0], 1.0)

    def test_a_watched_seat_that_could_not_be_read_is_asked_again(self):
        import dispatch_seat_handover as handover
        from peer_read_context import PeerReadContext
        arm, paths, target = self.armed_watch()
        snapshot = {"watch_root": steward._watch_root(), "watches": ((arm["watch_id"], arm),)}
        unread = SimpleNamespace(state="unreadable", harness="", session_id="")
        gone_on = SimpleNamespace(state="confirmed", harness="claude", session_id="sid-onward")
        seats = {}
        with mock.patch.object(handover, "resolve_recipient", side_effect=[unread, gone_on]) as asked, \
             mock.patch.object(steward, "native_agent", return_value={"result": {"agent": target}}):
            for _ in range(3):
                steward._publish_watch_readiness(
                    self.store, snapshot, read_context=PeerReadContext(registry_append_only=True),
                    incarnation="fixture", seats=seats)
        self.assertEqual(asked.call_count, 2)
        native = steward._read_json(paths.observation)["native_wait"]
        self.assertEqual((native["terminal_reason"], native["successor_session_id"]), ("session-replaced", "sid-onward"))

    def test_a_wake_publishes_an_armed_watch_again_only_when_what_it_reads_changed(self):
        arm, paths, target = self.armed_watch()
        published, counts, publish = [], [], steward._publish_watch_readiness

        def on_rest(number, _timeout):
            counts.append(len(published))
            if number == 6:
                self.assertEqual(counts[-3:], [counts[-1]] * 3, "nothing changed for some wakes")
                target["agent_status"] = "idle"
            if number == 9:
                raise self.Stop
            steward.shared_readiness.wake_runner(self.store.root)

        def watched(*args, **kwargs):
            published.append(target["agent_status"])
            if published.count("idle") == 1:
                raise OSError("no space left for a moment")
            return publish(*args, **kwargs)

        with mock.patch.object(steward, "_publish_watch_readiness", side_effect=watched):
            self.run_loop(took=40.0, on_rest=on_rest, watched=target)
        self.assertLessEqual(published.count("working"), 3, "the pass, the first wake, and the word it wrote")
        self.assertGreaterEqual(published.count("idle"), 2, "the next wake says so, and again when that failed")
        self.assertEqual(steward._read_json(paths.observation)["native_wait"]["agent_state"], "idle")


class AwayRecipientTest(peer._TmpRootMixin, unittest.TestCase):
    """What waits for a session that does not run on this server is tried again when something it
    waits for changed, else once a minute. The consumers, records, seats and registry are real; the
    sessions running now are the fixture's own list and the clock is moved by hand."""

    message, completion, close = RunnerRestTest.message, RunnerRestTest.completion, RunnerRestTest.close
    duty = RunnerRestTest.duty

    def setUp(self):
        super().setUp()
        os.environ["AGENT_HOME"] = str(ROOT)
        forget_recipients()
        self.store = steward.peer_obligations.ObligationStore(self.tmp_root)
        self.running, self.now, self.retry, self.tried = [], 100.0, {}, []
        self.after_try = lambda _duty_id: None
        for name in ("_resume_message_obligation", "_resume_registered_obligation"):
            consumer = getattr(steward, name)

            def tries(duty, *args, _consumer=consumer, **kwargs):
                self.tried.append(duty["id"])
                said = _consumer(duty, *args, **kwargs)
                self.after_try(duty["id"])
                return said

            self.enterContext(mock.patch.object(steward, name, side_effect=tries))
        self.enterContext(mock.patch.object(steward, "_pass_native_sessions",
                                            side_effect=lambda _context: self.running))
        self.enterContext(mock.patch.object(steward.time, "monotonic", side_effect=lambda: self.now))

    def look(self, after=0.0):
        """The duties one pass tries, ``after`` seconds later."""
        from peer_read_context import PeerReadContext
        self.now += after
        self.tried.clear()
        context = PeerReadContext(registry_append_only=True)
        with context.pinned_lineage():
            steward._reconcile_obligations(
                self.store, self.store.list(), read_context=context, retry_state=self.retry)
        return set(self.tried)

    def test_it_is_tried_once_a_minute_while_nothing_changes(self):
        waiting = {self.message("sid-gone"), self.message("sid-other"), self.completion(
            "ended", "opencode", closed=True), self.completion("runs", "opencode")}
        self.assertEqual(self.look(), waiting)
        self.look(after=1.0)   # what the first try wrote down is looked at once more
        late = self.message("sid-late")   # one that came half a minute after the others
        for _ in range(3):
            self.assertLessEqual(self.look(after=10.0), {late}, "a pass goes by without them")
        waiting.add(late)
        tried = [self.look(after=10.0) for _ in range(24)]   # four minutes
        self.assertEqual({frozenset(ran) for ran in tried}, {frozenset(), frozenset(waiting)}, "all in one pass")
        times = [10.0 * number for number, ran in enumerate(tried) if ran]
        self.assertTrue(all(45.0 <= later - earlier <= 60.0 for earlier, later in zip(times, times[1:])), times)
        self.assertEqual({self.store.get(duty)["state"] for duty in waiting}, {"pending"})

    def test_an_hour_and_thirty_days_come_no_more_than_a_minute_late(self):
        self.enterContext(mock.patch.object(steward.peer_obligations, "ensure_normal_runner", return_value=True))
        began, (_text, ref) = time.time(), steward.peer_message.prepare_peer_message(
            "a letter", {"harness": "claude", "session_id": "sid-sender", "name": "sender"},
            {"harness": "claude", "session_id": "sid-gone", "name": "gone"}, defer=True)
        message = steward._schedule_message_obligation(steward.peer_message._read_pending(ref), "gone")["id"]
        clock = mock.patch.multiple(steward.time, time=lambda: began + self.now,
                                    time_ns=lambda: int((began + self.now) * 1e9))

        def told():
            return self.store.get("delay-" + ref) is not None

        def closed():
            return self.store.get(message)["state"] == "cancelled"

        with clock, mock.patch("peer_steward_native.native_gone", return_value=True):   # no process, no conversation
            for due, happened in ((3600.0, told), (30 * 86400.0, closed)):
                with self.subTest(due=due):
                    self.now = due - 20.0
                    for _ in range(3):
                        self.look(after=5.0)
                    self.now = due - 0.1
                    self.look()
                    self.assertFalse(happened())
                    while not happened() and self.now < due + 600.0:
                        self.look(after=5.0)
                    self.assertLessEqual(self.now - due, 60.0)

    def test_what_another_carrier_writes_during_a_try_is_looked_at_by_the_next_pass(self):
        import dispatch_pending_delivery as pending_delivery
        ended, message = self.completion("ended", "opencode", closed=True), self.message("sid-gone")
        ref = self.store.get(message)["intent"]["ref"]
        self.look()
        self.look(after=1.0)

        def another_carrier(duty_id):
            self.after_try = lambda _duty_id: None
            if duty_id == ended:
                record, = pending_delivery.record_directory(
                    self.tmp_root, "sid-parent-ended").glob("delivery-*.json")
                pending_delivery.claim(self.tmp_root, "sid-parent-ended", record.stem, claim_owner="another-courier",
                                       lease_seconds=30, require_generation_proof=False, jobs=self.jobs_path)
            else:
                row = steward.peer_message._read_pending(ref)
                steward.peer_message._save_pending(dict(row, held={"reason": "busy", "at": 1.0}))

        for duty in (ended, message):
            with self.subTest(duty):
                only = [self.store.get(duty)]
                with mock.patch.object(self.store, "list", return_value=only):
                    self.retry.clear()
                    self.after_try = another_carrier
                    self.assertEqual(self.look(after=1.0), {duty})
                    self.assertEqual(self.look(after=1.0), {duty}, "no try has seen what was written")
                    self.look(after=1.0)
                    self.assertEqual(self.look(after=1.0), set())

    def test_whatever_it_waits_for_has_it_tried_by_the_next_pass(self):
        import dispatch_pending_delivery as pending_delivery
        import dispatch_recipient_inbox as inbox
        message, other = self.message("sid-gone"), self.message("sid-other")
        ended, runs = self.completion("ended", "opencode", closed=True), self.completion("runs", "opencode")
        ref = self.store.get(other)["intent"]["ref"]

        def record_changes():
            record, = pending_delivery.record_directory(self.tmp_root, "sid-parent-ended").glob("delivery-*.json")
            pending_delivery.claim(self.tmp_root, "sid-parent-ended", record.stem, claim_owner="another-courier",
                                   lease_seconds=30, require_generation_proof=False, jobs=self.jobs_path)

        def message_changes():
            row = steward.peer_message._read_pending(ref)
            steward.peer_message._save_pending(dict(row, held={"reason": "busy", "at": 1.0}))

        for name, happens, expected in (
                ("its session opened", lambda: self.running.append({"harness": "claude", "sid": "sid-gone"}), message),
                ("a seat went on", lambda: inbox.bump_edge_generation(self.tmp_root), other),
                ("a supervisor was named", lambda: steward.peer_message.grant_steward(
                    "claude", "sid-supervisor", {"harness": "claude", "session_id": "sid-other", "name": "other"},
                    "steer", "2026-12-30T00:00:00Z", source="explicit"), other),
                ("its message", message_changes, other),
                ("its completion record", record_changes, ended),
                ("its job ended", lambda: self.close("runs"), runs)):
            with self.subTest(name):
                self.running = list(self.running)
                for after in (7.0, 61.0, 1.0):
                    self.look(after=after)
                self.assertNotIn(expected, self.look(after=1.0))
                happens()
                self.assertIn(expected, self.look(after=1.0))

    def test_nothing_is_put_off_while_the_sessions_cannot_all_be_read(self):
        waiting = {self.message("sid-gone"), self.completion("ended", "opencode", closed=True)}
        for table in (None, type("Partial", (list,), {"unread": frozenset({"codex"})})()):
            with self.subTest(table=table):
                self.running = table
                self.assertEqual(self.look(), waiting)
                self.assertEqual(self.look(after=15.0), waiting)

    def test_a_wake_reads_a_message_again_only_when_it_or_the_sessions_changed(self):
        from peer_read_context import PeerReadContext
        duties = [self.message("sid-%d" % number) for number in range(20)]
        read, reads, letters = steward.peer_message._read_pending, [], steward.peer_message._pending_dir()

        def opened(real):
            def counted(path, *args, **kwargs):
                if isinstance(path, (str, Path)) and Path(path).parent == letters and str(path).endswith(".json"):
                    reads.append(Path(path).stem)
                return real(path, *args, **kwargs)
            return counted

        def wake():
            reads.clear()
            return [duty["id"] for duty in steward._woken_duties(
                self.store, set(duties), 0.0, PeerReadContext(registry_append_only=True))]

        with mock.patch("builtins.open", opened(open)), mock.patch.object(os, "open", opened(os.open)):
            self.assertEqual(wake(), [])
            self.assertEqual((wake(), len(reads)), ([], 0))
            ref = self.store.get(duties[3])["intent"]["ref"]
            steward.peer_message._save_pending(dict(read(ref), held={"reason": "busy", "at": 1.0}))
            self.assertEqual((wake(), set(reads)), ([], {ref}))
            for after in (0.0, 1.0, 1.0, 3.0, 5.0):   # a window nobody writes to opens, and all is quiet again
                self.running = [{"harness": "claude", "sid": "sid-unrelated"}]
                self.now += after
                self.assertEqual((wake(), len(reads)), ([], 0))
            self.running = [*self.running, {"harness": "claude", "sid": "sid-7"}]
            self.assertEqual((wake(), len(reads)), ([duties[7]], 0))

    def test_a_wake_takes_a_message_as_soon_as_what_kept_it_unread_is_back(self):
        import dispatch_seat_handover as handover
        import dispatch_recipient_inbox as inbox
        from peer_read_context import PeerReadContext
        sealed, moved = self.message("sid-here"), self.message(
            "sid-before", refs=["peer-request:rq-000001:1:request"])
        seal = next(self.tmp_root.rglob("transfers/**/*%s*" % self.store.get(sealed)["intent"]["ref"]))
        peer.SessionNoticeIntegrationCorrectionTest.edge(self, "claude", "sid-before", "sid-after")
        inbox.bump_edge_generation(self.tmp_root)
        self.running = [{"harness": "claude", "sid": "sid-here"}, {"harness": "claude", "sid": "sid-after"}]
        both = {sealed, moved}

        def wake():
            handover._LINEAGE_GRAPH_CACHE.clear()
            return {duty["id"] for duty in steward._woken_duties(
                self.store, both, 0.0, PeerReadContext(registry_append_only=True))}

        aside = seal.with_name("aside")
        seal.rename(aside)
        self.assertEqual((wake(), wake()), ({moved}, {moved}))
        aside.rename(seal)
        self.assertEqual((wake(), wake()), (both, both), "no word of the message itself was written")
        for after in (7.0, 1.0):   # the seats cannot be read for a moment, also once the sessions have stood
            self.now += after
            steward._MESSAGE_RECIPIENTS["rows"].clear()
            with mock.patch.object(handover, "_pass_lineage_graph", side_effect=OSError("unreadable for a moment")):
                self.assertEqual(wake(), {sealed})
                self.look()   # nor is anything put off by it
            self.assertEqual(wake(), both)

    def test_a_message_to_a_name_goes_when_a_session_of_that_name_opens(self):
        import peer_address
        self.enterContext(mock.patch.object(steward.peer_obligations, "ensure_normal_runner", return_value=True))
        self.enterContext(mock.patch.object(peer_address, "native_sessions", side_effect=lambda: self.running))
        self.enterContext(mock.patch.object(peer_address, "_registry_name", side_effect=lambda _harness, sid: (
            {"sid-builder": "builder"}.get(sid))))
        _text, ref = steward.peer_message.prepare_peer_message(
            "a letter", {"harness": "claude", "session_id": "sid-sender", "name": "sender"},
            {"harness": None, "session_id": None, "name": "builder"}, defer=True, original_target="builder")
        message = steward._schedule_message_obligation(steward.peer_message._read_pending(ref), "builder")["id"]
        self.look()
        self.assertEqual(self.store.get(message)["observation"]["reason"], "target-name-not-found")
        for wait in (1.0, 2.0, 4.0, 8.0, 16.0, 32.0):
            self.assertEqual(self.look(after=wait), {message})
        self.assertEqual(self.look(after=5.0), set(), "it has come down to once a minute")
        self.running = [{"harness": "claude", "sid": "sid-builder", "pid": os.getpid(), "env": {}, "binding": None}]
        self.assertEqual(self.look(after=1.0), {message})
        self.assertEqual(steward.peer_message._read_pending(ref)["bound_to"]["session_id"], "sid-builder")

    def test_running_jobs_of_one_session_share_one_listing_a_pass(self):
        import dispatch_session_sweep as sweep
        jobs = {self.completion("job-%d" % number, "opencode", parent_sid="sid-parent") for number in range(4)}
        self.running = [{"harness": "opencode", "sid": "sid-parent"}]
        with mock.patch.object(sweep, "addressed_records", side_effect=sweep.addressed_records) as listed:
            for _ in range(2):
                listed.reset_mock()
                self.assertEqual(self.look(after=10.0), jobs, "their session runs: every pass asks them")
                self.assertEqual(listed.call_count, 1)


class FleetDuplicateObservationTest(peer._TmpRootMixin, unittest.TestCase):
    notice = fixture.ObservationTest.notice
    edge = fixture.ObservationTest.edge
    handoff = fixture.ObservationTest.handoff
    registered_record = fixture.ObservationTest.registered_record
    snapshot = fixture.ObservationTest.snapshot

    def setUp(self):
        super().setUp()
        os.environ["AGENT_HOME"] = str(ROOT)
        handover._LINEAGE_GRAPH_CACHE.clear()

    def assert_both_orders(self, record, storage, duplicate, expected, *, live=()):
        first = pending.record_path(self.tmp_root, storage, record["delivery_id"])
        other = self.tmp_root / "second-root"
        other.mkdir()
        jobs = other / "jobs.log"
        jobs.touch()
        second = pending.record_path(other, storage, record["delivery_id"])
        second.parent.mkdir(parents=True)
        second.write_text(json.dumps(duplicate))
        expired = first.parent / "legacy-expired.json"
        expired.write_text('{"state":"expired"}')
        retained = other / "supervisor-state/obligations/batch-retained.json"
        retained.parent.mkdir(parents=True)
        retained.write_text('{"state":"unknown"}')
        paths = (first, second, expired, retained, self.jobs_path, jobs)
        before = {p: self.snapshot(p) for p in paths}
        results = []
        for roots in ([self.jobs_path, jobs], [jobs, self.jobs_path]):
            counts = dispatch._pending_delivery_counts([str(p) for p in roots], session_observation={
                "complete": True, "herdr_complete": True, "process_complete": True,
                "native_sid_complete": True, "live": set(live)})
            self.assertEqual(counts, dict(pending=2, expired=1, retained_batch_duties=1,
                                          no_recipient=expected))
            results.append(counts)
        self.assertEqual(before, {p: self.snapshot(p) for p in paths})
        print(json.dumps(dict(orders=results, bytes_mtime_unchanged=True)))

    def dead_notice(self):
        record = self.notice(sid="dead-A")
        tidy._append_ledger_entry(tidy.Seat("pane", "dead-A"),
                                 dict(event="start", harness="claude", sid="dead-A"))
        return record

    def test_unresolved_duplicate_body_is_unknown_in_both_orders(self):
        record = self.dead_notice()
        duplicate = dict(record, receipt=None)
        self.assertIsNone(handover.record_recipient_binding(duplicate, "dead-A", harness="claude"))
        self.assert_both_orders(record, "dead-A", duplicate, None)

    def test_malformed_notice_body_is_unknown_in_both_orders(self):
        record = self.dead_notice()
        duplicate = dict(record, receipt={"kind": "notice"})
        self.assertIsNone(handover.record_recipient_binding(duplicate, "dead-A", harness="claude"))
        self.assert_both_orders(record, "dead-A", duplicate, None)

    def test_valid_identical_dead_duplicates_count_once(self):
        record = self.dead_notice()
        self.assert_both_orders(record, "dead-A", record, 1)

    def test_valid_identical_live_duplicates_keep_known_zero(self):
        record = self.dead_notice()
        self.assert_both_orders(record, "dead-A", record, 0, live={('claude', 'dead-A')})

    def conflicting_registered(self, *, different_harness):
        first, record, _ = self.registered_record("duplicate", "codex")
        second = dict(first, attempt_id="att-" + "e" * 32, route_id="rt-" + "e" * 16)
        with self.jobs_path.open("a") as stream:
            stream.write("now\trunning\t/w\t/w\ttask\t" +
                         ",".join(k + "=" + v for k, v in second.items()) + "\n")
        target_harness = "opencode" if different_harness else "codex"
        target_sid = "duplicate-Z" if different_harness else "different-holder"
        tidy._append_ledger_entry(tidy.Seat("pane", "different-binding"), dict(
            event="handover", source="retire", harness=target_harness, sid=target_sid,
            **{"from": "duplicate-B"}, ts=3, bindings=[handover.binding_of(self.jobs_path, second)]))
        duplicate = dict(record, attempt_ids=[second["attempt_id"]])
        self.assertEqual(handover.record_recipient_binding(record, "duplicate-A", harness="claude"),
                         ("codex", "duplicate-Z"))
        self.assertEqual(handover.record_recipient_binding(duplicate, "duplicate-A", harness="claude"),
                         (target_harness, target_sid))
        return first, second, record, duplicate

    def test_distinct_valid_sid_bindings_for_one_identity_stay_unknown(self):
        _, _, record, duplicate = self.conflicting_registered(different_harness=False)
        self.assert_both_orders(record, "duplicate-A", duplicate, None,
                                live={("codex", "duplicate-Z")})

    def test_same_sid_on_distinct_valid_harnesses_stays_unknown(self):
        _, _, record, duplicate = self.conflicting_registered(different_harness=True)
        self.assert_both_orders(record, "duplicate-A", duplicate, None,
                                live={("codex", "duplicate-Z"), ("opencode", "duplicate-Z")})

    def test_mixed_aggregate_duplicate_stays_unknown(self):
        first, second, record, _ = self.conflicting_registered(different_harness=True)
        duplicate = dict(record, attempt_ids=[first["attempt_id"], second["attempt_id"]])
        self.assertIsNone(handover.record_recipient_binding(duplicate, "duplicate-A", harness="claude"))
        self.assert_both_orders(record, "duplicate-A", duplicate, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
