#!/usr/bin/env python3
"""Temporary-root checks for durable peer obligations and native readiness."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import fcntl
import contextlib
import errno
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import peer_obligations as obligations
from dispatch_contract import pidfd_open
import dispatch_batch_obligations as batch_obligations
from split_module_fixture import split_patch

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent / "tools") not in sys.path:
    sys.path.append(str(_HERE.parent / "tools"))
import fixture_processes  # noqa: E402
_STEWARD_SPEC = importlib.util.spec_from_file_location(
    "peer_steward_under_obligation_test", str(_HERE / "peer-steward.py"))
peer_steward = importlib.util.module_from_spec(_STEWARD_SPEC)
_STEWARD_SPEC.loader.exec_module(peer_steward)
import peer_session_fixture  # noqa: E402
peer_session_fixture.install(peer_steward)


def _pidfd_handoff_available():
    if not callable(getattr(signal, "pidfd_send_signal", None)):
        return False
    try:
        fd = pidfd_open(os.getpid())
    except OSError as exc:
        if exc.errno == errno.ENOSYS:
            return False
        raise
    try:
        signal.pidfd_send_signal(fd, 0)
    except OSError as exc:
        if exc.errno == errno.ENOSYS:
            return False
        raise
    finally:
        os.close(fd)
    return True


_PIDFD_HANDOFF = _pidfd_handoff_available()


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


class ObligationStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = self.root / "route-jobs.tsv"
        self.jobs.touch()
        self._saved_env = dict(os.environ)
        os.environ.update({
            "HOME": str(self.root / "home"),
            "XDG_STATE_HOME": str(self.root / "xdg-state"),
            "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
            "HARNESS_STATE_ROOT": str(self.root / "harness-state"),
            "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-ledger"),
            "AGENT_DISPATCH_JOBS": str(self.jobs),
            "CODEX_HOME": str(self.root / "home" / ".codex"),
            "CLAUDE_CONFIG_DIR": str(self.root / "home" / ".claude"),
        })
        self.store = obligations.ObligationStore(self.root)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved_env)
        self.temp.cleanup()

    @staticmethod
    def _exact_received(ref, digest, recipient, received_at=123.0):
        binding = {"recipient": dict(recipient), "watches": []}
        return {"ref": ref, "body_sha256": digest, "state": "received",
                "to": dict(recipient), "refs": [], "receipt": "exact-peer-ref",
                "received_at": received_at,
                "exact_receiver_receipt": {
                    "receipt_type": "exact-peer-ref",
                    "provenance": "validated-peer-ref-receiver-v1",
                    "transfer_ref": ref, "transfer_body_sha256": digest,
                    "effective_recipient": dict(recipient),
                    "recipient_binding": binding, "received_at": received_at}}

    def registered_transfer(self, harness="codex", *, prepare=True, member_count=2, suffix=""):
        """Two exact routes and their real retained producer/dispatch bindings."""
        import dispatch_pending_delivery as pending
        from route_identity import route_hash
        from harness_capabilities import parent_completion
        carrier = parent_completion(harness)["carrier"]
        label = harness + suffix
        sid = "retained-" + label
        members, duties, metas = [], [], []
        for index in range(member_count):
            aid, did, rid = (f"att-retained-{label}-{index}",
                             f"delivery-retained-{label}-{index}", f"rt-retained-{label}-{index}")
            route = {"route_id": rid, "parent_cycle_id": "cycle-retained-" + label,
                     "nodes": [{"id": "frame"}]}
            route["route_hash"] = route_hash(route)
            rp = self.root / (rid + ".json")
            rp.write_text(json.dumps(route))
            body = {"schema_version": 2, "state": "ready", "parent_attempt_id": "att-parent",
                    "job_registry": str(self.jobs), "delivery_classification": "success",
                    "children": [{"attempt_id": aid, "status": "done", "readiness": "ready",
                        "reason": "terminal-complete", "required_action": "advance-completed",
                        "harness": harness, "delivery_classification": "success"}]}
            record = pending.create(self.root, recipient_kind=carrier, recipient_key=sid,
                delivery_id=did, session_generation="", session_generation_supported="0",
                attempt_ids=[aid], parent_attempt_id="att-parent", route_id=rid, route_node="frame",
                receipt=body, receipt_digest=pending._canonical_receipt_digest(body), row_revisions={aid: "revision"})
            meta = dict(attempt_id=aid, attempt_schema_version="2", dispatch_depth="1",
                registered_worker="1", worker_type="frame", parent_sid=sid, parent_harness=harness,
                parent_attempt_id="att-parent", parent_completion_delivery=carrier,
                delivery_intent="1", delivery_intent_at_ns=str(time.monotonic_ns()),
                delivery_id=did, delivery_receipt_digest=record["receipt_digest"],
                delivery_row_revision="revision", failure_class="pass", note="completed-marker",
                launch_outcome="reaped-before-publish", route_file=str(rp), route_id=rid,
                route_hash=route["route_hash"], route_node="frame")
            with self.jobs.open("a") as handle:
                handle.write("now\tdone\t/fixture/repo\t/fixture/wt\tframe\t" +
                             ",".join(key + "=" + value for key, value in meta.items()) + "\n")
            identity = dict(jobs=str(self.jobs), attempt_id=aid, session_id=sid,
                            harness=harness, server="default")
            duty = self.store.create(obligations.stable_duty_id("registered-batch", identity),
                                     "registered-batch", identity, {"carrier": carrier})
            members.append(record)
            duties.append(duty)
            metas.append(meta)
        if not prepare:
            return sid, members, duties, metas
        owner = "retained-rewake:" + duties[0]["id"]
        claimed = pending.claim_ready_batch(self.root, sid, members[0]["delivery_id"],
            claim_owner=owner, lease_seconds=30, require_generation_proof=False, jobs=self.jobs)
        self.assertEqual(len(claimed), member_count)
        recipient = {"harness": harness, "session_id": sid}
        bindings = [dict(duty_id=duty["id"], jobs=str(self.jobs), attempt_id=meta["attempt_id"],
            carrier=carrier, recipient_sid=sid, storage_recipient=sid,
            delivery_id=record["delivery_id"], receipt_digest=record["receipt_digest"], claim_owner=owner)
            for duty, meta, record in zip(duties, metas, members)]
        producer = dict(schema="registered-runtime-completion-v1", duty_id=duties[0]["id"],
            jobs=str(self.jobs), attempt_id=metas[0]["attempt_id"], carrier=carrier,
            delivery_id=members[0]["delivery_id"], receipt_digest=members[0]["receipt_digest"],
            recipient=recipient, route_id=metas[0]["route_id"], route_node="frame",
            dispatch_notices=[{key: binding[key] for key in ("duty_id", "attempt_id", "delivery_id",
                "storage_recipient", "receipt_digest", "claim_owner")} for binding in bindings])
        refs = [value for binding in bindings for value in (
            binding["duty_id"], binding["attempt_id"], binding["delivery_id"])]
        message = "\n".join(__import__("dispatch_recipient_receipt").receipt_marker(record, sid)
                             for record in claimed)
        peer = peer_steward.peer_message
        _text, ref = peer.prepare_peer_message(message,
            {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
            recipient, defer=True, refs=refs, producer_binding=producer)
        peer.bind_dispatch_notice(ref, bindings)
        transfer = peer._read_pending(ref)
        self.assertEqual(len(list(obligations._registered_delivery_bindings(transfer))), member_count)
        return ref, recipient, claimed, metas

    def resume_registered_case(self, late):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        sid, records, duties, metas = self.registered_transfer("codex", prepare=False)
        sent = []
        def continued(record, **_kwargs):
            if late and record["delivery_id"] == records[-1]["delivery_id"]:
                tidy._append_ledger_entry(tidy.Seat("pane", "retained-late-member"),
                    dict(event="handover", source="retire", harness="codex", sid="new-holder",
                         **{"from": sid}, ts=1, bindings=[handover.binding_of(self.jobs, metas[0])]))
        def courier(args, *, expected_recipient, on_prepared, producer_binding):
            body = Path(args.body_file).read_text()
            peer = peer_steward.peer_message
            _text, ref = peer.prepare_peer_message(body,
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                {"harness": expected_recipient[0], "session_id": expected_recipient[1]},
                defer=True, refs=args.ref, producer_binding=producer_binding)
            on_prepared(ref)
            transfer = peer._read_pending(ref)
            self.assertEqual(len(list(obligations._registered_delivery_bindings(transfer))), 2)
            self.assertTrue(obligations.registered_submission_current(transfer))
            sent.append(transfer)
            return 3
        agents = {"result": {"agents": [{"agent": "codex", "pane_id": "w1:pRetained",
            "agent_session": {"value": sid}}]}}
        with mock.patch.object(peer_steward.subprocess, "run", return_value=type("Result", (), {
                "stdout": json.dumps(agents), "returncode": 0})()), \
                mock.patch.object(peer_steward, "_resolve_target", return_value=("codex", sid)), \
                mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier), \
                mock.patch("dispatch_notice_state.keep_claim", return_value=True), \
                mock.patch("dispatch_supervision.continue_for_parent", side_effect=continued):
            peer_steward._resume_registered_obligation(duties[0], self.store)
        self.assertEqual(len(sent), 0 if late else 1)
        for record in records:
            current = pending.read(self.root, sid, record["delivery_id"])
            self.assertEqual(current["state"], "pending" if late else "sent-ambiguous")
            self.assertEqual(pending.received_ack_identity(current, sid, record["delivery_id"]),
                             pending.received_ack_identity(record, sid, record["delivery_id"]))
        if sent:
            self.assertEqual(len(sent[0]["dispatch_notices"]), 2)
            self.assertTrue(all(record["delivery_id"] in sent[0]["text"] for record in records))

    def test_registered_resume_reads_the_native_census_once_per_pass_and_a_stale_table_loses_nothing(self):
        """One table per read pass feeds ``presence``; a stale table acts like today's race.

        A stale ``present`` (the session ended after the table was read) goes through the
        existing claim, submission fence and ack check, so nothing is acked or completed
        here. A stale ``absent`` withholds delivery for this pass only and keeps every
        record pending; the next pass reads a fresh table and delivers."""
        import dispatch_pending_delivery as pending
        from peer_read_context import PeerReadContext
        import peer_address
        sid, records, duties, _metas = self.registered_transfer("codex", prepare=False)
        sent, reads = [], []

        def courier(args, *, expected_recipient, on_prepared, producer_binding):
            peer = peer_steward.peer_message
            _text, ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                {"harness": expected_recipient[0], "session_id": expected_recipient[1]},
                defer=True, refs=args.ref, producer_binding=producer_binding)
            on_prepared(ref)
            sent.append(ref)
            return 3

        def run(context, inventory):
            with mock.patch.object(peer_steward.subprocess, "run", return_value=type("Result", (), {
                    "stdout": json.dumps(inventory), "returncode": 0})()), \
                    mock.patch.object(peer_steward, "_resolve_target", return_value=("codex", sid)), \
                    mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier), \
                    mock.patch("dispatch_notice_state.keep_claim", return_value=True):
                peer_steward._resume_registered_obligation(
                    self.store.get(duties[0]["id"]), self.store, read_context=context)

        live = {"result": {"agents": [{"agent": "codex", "pane_id": "w1:pCensus",
                                       "agent_session": {"value": sid}}]}}
        gone = {"result": {"agents": []}}
        stale_absent = PeerReadContext(registry_append_only=True)
        stale_absent.native_sessions(lambda: reads.append("absent") or [])
        run(stale_absent, live)  # the session appeared after this pass read its table
        self.assertEqual(reads, ["absent"], "the pass's one table is not read again")
        self.assertEqual(sent, [])
        self.assertNotEqual(self.store.get(duties[0]["id"])["state"], "complete")
        for record in records:
            self.assertEqual(pending.read(self.root, sid, record["delivery_id"])["state"], "pending")
        stale_present = PeerReadContext(registry_append_only=True)
        stale_present.native_sessions(lambda: reads.append("present") or [
            {"harness": "codex", "sid": sid, "pid": 0, "env": {}, "binding": None}])
        run(stale_present, gone)  # the session ended after this pass read its table
        self.assertEqual(reads, ["absent", "present"])
        self.assertEqual(len(sent), 1, "the stale table's present reached the courier, as a race would")
        self.assertNotEqual(self.store.get(duties[0]["id"])["state"], "complete")
        for record in records:
            self.assertNotEqual(pending.read(self.root, sid, record["delivery_id"])["state"], "acked")
        # A new pass reads the table itself and corrects the stale view.
        before = len(sent)
        with mock.patch.object(peer_address, "native_sessions", wraps=peer_address.native_sessions) as census:
            run(PeerReadContext(registry_append_only=True), gone)
        self.assertEqual(census.call_count, 1)
        self.assertEqual(len(sent), before, "the session is gone: nothing more is sent")
        self.assertNotEqual(self.store.get(duties[0]["id"])["state"], "complete")

    def test_registered_resume_producer_binds_every_real_route_member(self):
        self.resume_registered_case(False)

    def test_registered_resume_holds_group_after_later_member_continuation_redirects_first(self):
        self.resume_registered_case(True)

    def test_registered_same_sid_cross_harness_handover_reaches_current_pair(self):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        for source, target in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(source=source, target=target):
                sid, records, duties, metas = self.registered_transfer(source, prepare=False)
                tidy._append_ledger_entry(tidy.Seat("pane", "same-sid-pair-" + source),
                    dict(event="handover", source="retire", harness=target, sid=sid,
                         **{"from": {"harness": source, "sid": sid}}, ts=1,
                         bindings=[handover.binding_of(self.jobs, meta) for meta in metas]))
                self.assertEqual(handover.record_recipient_binding(records[0], sid,
                    harness=source, jobs=self.jobs), (target, sid))
                sent = []
                def courier(args, *, expected_recipient, on_prepared, producer_binding):
                    self.assertEqual(expected_recipient, (target, sid))
                    peer = peer_steward.peer_message
                    _text, ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                        {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                        {"harness": target, "session_id": sid}, defer=True, refs=args.ref,
                        producer_binding=producer_binding)
                    on_prepared(ref)
                    transfer = peer._read_pending(ref)
                    self.assertEqual(len(list(obligations._registered_delivery_bindings(transfer))), 2)
                    self.assertTrue(obligations.registered_submission_current(transfer))
                    sent.append(transfer)
                    return 3
                agents = {"result": {"agents": [{"agent": harness, "pane_id": "w1:p-" + harness,
                    "agent_session": {"value": sid}} for harness in (source, target)]}}
                with mock.patch.object(peer_steward.subprocess, "run", return_value=type("Result", (), {
                        "stdout": json.dumps(agents), "returncode": 0})()), \
                        mock.patch.object(peer_steward, "_resolve_target", side_effect=lambda pane, *_a, **_kw:
                            (pane.removeprefix("w1:p-"), sid)), \
                        mock.patch.object(peer_steward, "_settle_claude_native_dispatch_receipt", return_value=False), \
                        mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier), \
                        mock.patch.object(peer_steward, "_current_shell_binding", side_effect=lambda h, s: (
                            ({"harness": h, "sid": s, "incarnation": "i1", "host_pid": 4242, "host_start": "1",
                              "native_pid": 4243, "native_start": "1", "socket": "/nonexistent.sock"}, "")
                            if h == "claude" else (None, "attachment-unavailable"))), \
                        mock.patch("session_shell.control",
                                   return_value={"ok": True, "state": "idle", "empty": True}), \
                        mock.patch("dispatch_notice_state.keep_claim", return_value=True):
                    # A Claude target is held only for a resting shell: this one rests.
                    peer_steward._resume_registered_obligation(duties[0], self.store)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]["to"], {"harness": target, "session_id": sid})
                self.assertTrue(all(pending.read(self.root, sid, record["delivery_id"])["state"]
                                    == "sent-ambiguous" for record in records))

    def test_registered_deferred_write_and_native_add_check_every_bound_member(self):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        for harness in ("claude", "codex", "opencode"):
            ref, recipient, records, metas = self.registered_transfer(harness)
            def move(index):
                tidy._append_ledger_entry(tidy.Seat("pane", "retained-away-" + harness),
                    dict(event="handover", source="retire", harness=harness,
                         sid="next-holder", **{"from": recipient["session_id"]}, ts=time.monotonic_ns(),
                         bindings=[handover.binding_of(self.jobs, metas[index])]))
            if harness == "codex":
                added = []
                def send(*args, **kwargs):
                    move(0)
                    kwargs["before_add"]()
                    added.append(kwargs["message"])
                    return {"status": "queued", "queued_submission_id": "q"}
                with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value=self.root / "native.sock"), \
                        mock.patch.object(queue, "send_at_least_once", side_effect=send):
                    result = peer.deliver_pending_codex(ref)
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(added, [])
            else:
                reserved = peer.reserve_pending_herdr(ref, recipient)
                self.assertIsNotNone(reserved)
                move(1)
                self.assertIsNone(peer.begin_pending_write(reserved, recipient=recipient))
            self.assertNotEqual(peer._read_pending(ref)["state"], "received")
            self.assertTrue(all(pending.read(self.root, recipient["session_id"], record["delivery_id"])["state"]
                                != "acked" for record in records))

    def test_registered_deferred_transfer_renews_only_its_unsent_exact_claim(self):
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        ref, recipient, records, _metas = self.registered_transfer("claude")
        for record in records:
            path = pending.record_path(self.root, recipient["session_id"], record["delivery_id"])
            raw = json.loads(path.read_text())
            raw.update(state="sent-ambiguous", claim_deadline_ns=time.monotonic_ns() - 1)
            path.write_text(json.dumps(raw))
        reserved = peer.reserve_pending_herdr(ref, recipient)
        self.assertIsNotNone(reserved)
        self.assertEqual(peer.begin_pending_write(reserved, recipient=recipient)["state"], "unverified")
        self.assertIsNone(peer.begin_pending_write(reserved, recipient=recipient))
        for record in records:
            fresh = pending.read(self.root, recipient["session_id"], record["delivery_id"])
            self.assertGreater(fresh["claim_deadline_ns"], time.monotonic_ns())
            self.assertEqual(fresh["attempts"], record["attempts"])
            self.assertEqual(pending.received_ack_identity(fresh, recipient["session_id"], record["delivery_id"]),
                             pending.received_ack_identity(record, recipient["session_id"], record["delivery_id"]))

    def test_registered_pending_body_keeps_original_identity_at_both_write_boundaries(self):
        import dispatch_pending_delivery as pending
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        for harness, index in (("claude", 0), ("codex", 1)):
            with self.subTest(harness=harness, index=index):
                ref, recipient, records, _metas = self.registered_transfer(harness)
                reserved = peer.reserve_pending_herdr(ref, recipient) if harness == "claude" else None
                path = pending.record_path(self.root, recipient["session_id"], records[index]["delivery_id"])
                raw = json.loads(path.read_text())
                raw["route_node"] = "changed-original-identity"
                path.write_text(json.dumps(raw))
                before = path.read_bytes()
                if reserved:
                    self.assertIsNone(peer.begin_pending_write(reserved, recipient=recipient))
                else:
                    added = []
                    def send(*_args, **kwargs):
                        kwargs["before_add"]()
                        added.append(kwargs["message"])
                        return {"status": "queued", "queued_submission_id": "q"}
                    with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value=self.root / "native.sock"), \
                            mock.patch.object(queue, "send_at_least_once", side_effect=send):
                        result = peer.deliver_pending_codex(ref)
                    self.assertEqual(result["status"], "unverified")
                    self.assertEqual(added, [])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(peer._read_pending(ref)["state"], "pending")

    def test_registered_reference_payload_keeps_original_marker_identity(self):
        import dispatch_pending_delivery as pending
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        ref, recipient, records, _metas = self.registered_transfer("codex")
        original = peer._read_pending(ref)
        body = original["text"].split("\n\n(runtime-from:", 1)[0] + "\n" + "x" * 20000
        with mock.patch.object(peer, "_reference_access_evidence_valid", return_value=True):
            _text, referenced = peer.prepare_peer_message(body, original["from"], recipient,
                defer=True, refs=original["refs"], producer_binding=original["producer_binding"],
                reference_evidence={"fixture": "private-source-read-access"})
        peer.bind_dispatch_notice(referenced, original["dispatch_notices"])
        message = peer._read_pending(referenced)
        self.assertIsNotNone(message.get("body_ref"))
        self.assertTrue(peer._registered_submission_current(message))
        path = pending.record_path(self.root, recipient["session_id"], records[-1]["delivery_id"])
        raw = json.loads(path.read_text())
        raw["route_node"] = "changed-reference-identity"
        path.write_text(json.dumps(raw))
        added = []
        def send(*_args, **kwargs):
            kwargs["before_add"]()
            added.append(kwargs["message"])
            return {"status": "queued", "queued_submission_id": "q"}
        with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value=self.root / "native.sock"), \
                mock.patch.object(queue, "send_at_least_once", side_effect=send):
            result = peer.deliver_pending_codex(referenced)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(added, [])

    def test_registered_hook_context_recovery_preserves_existing_native_boundary(self):
        peer = peer_steward.peer_message
        ref, recipient, _records, _metas = self.registered_transfer("claude")
        original = peer._read_pending(ref)
        for state, reason in (("queued", "native-queue-accepted"), ("unverified", "native-inflight")):
            peer._save_pending(dict(original, state=state, receipt=reason))
            self.assertFalse(obligations.registered_submission_current(peer._read_pending(ref)))
        peer._save_pending(dict(original, state="queued", receipt="hook-context-emitted"))
        reserved = peer.reserve_pending_herdr(ref, recipient, receipt="hook-context-inflight",
                                              allow_hook_context_recovery=True)
        self.assertIsNotNone(reserved)
        self.assertEqual(peer.begin_pending_write(reserved, recipient=recipient,
            receipt="hook-context-inflight")["state"], "unverified")

    def test_list_reuses_json_generation_and_observes_external_changes(self):
        first = self.store.create("cached-one", "message", {}, {"ref": "a" * 32})
        second = self.store.create("cached-two", "retire", {}, {"target": "pane"})
        self.store.reset_discovery_metrics()

        listed = self.store.list(states={"pending"})
        self.assertEqual({row["id"] for row in listed}, {first["id"], second["id"]})
        listed[0]["intent"]["mutated"] = True
        self.assertEqual(len(self.store.list(states={"pending"})), 2)
        metrics = self.store.discovery_metrics()
        # Each record is read once in total: by the first-use index rebuild
        # (which now seeds the list cache) or by the list read itself.
        self.assertEqual(metrics["json_reads"] + metrics["active_rebuild_reads"], 2)
        self.assertEqual(metrics["json_parses"], metrics["json_reads"])
        self.assertGreaterEqual(metrics["stat_calls"], 2)

        path = self.store._record_path(first["id"])
        old_mtime = path.stat().st_mtime_ns
        raw = path.read_text(encoding="utf-8")
        self.assertIn('"state":"pending"', raw)
        changed = raw.replace('"state":"pending"', '"state":"unknown"')
        self.assertEqual(len(raw), len(changed))
        path.write_text(changed, encoding="utf-8")
        os.utime(path, ns=(old_mtime, old_mtime))
        self.assertNotIn(first["id"], {row["id"] for row in self.store.list(states={"pending"})})
        self.assertIn(first["id"], {row["id"] for row in self.store.list(states={"unknown"})})
        self.assertNotIn("mutated", self.store.get(first["id"])["intent"])

        peer = obligations.ObligationStore(self.root)
        peer.create("cached-three", "message", {}, {"ref": "c" * 32})
        self.assertIn("cached-three", {row["id"] for row in self.store.list(states={"pending"})})
        self.store._record_path(second["id"]).unlink()
        self.assertNotIn(second["id"], {row["id"] for row in self.store.list(states={"pending"})})

        refreshed = self.store.get(first["id"])
        self.store.update(first["id"], state="complete")
        self.assertEqual(self.store.list(states={"complete"})[0]["state"], "complete")
        self.assertEqual(refreshed["state"], "unknown")

    def test_terminal_files_are_not_restatted_after_unrelated_directory_changes(self):
        first = self.store.create("terminal-cache-one", "readiness-observation", {}, {})
        second = self.store.create("terminal-cache-two", "readiness-observation", {}, {})
        self.store.update(first["id"], state="complete", result="consumer-exited")
        self.store.update(second["id"], state="cancelled", result="consumer-exited")
        terminal_at = self.store.get(first["id"])["terminal_at"]
        self.assertEqual(self.store.list(), [])
        self.store.reset_discovery_metrics()
        self.assertEqual(self.store.list(), [])
        metrics = self.store.discovery_metrics()
        self.assertEqual(metrics["stat_calls"], 0)
        self.assertEqual(metrics["active_full_scans"], 0)

        self.store.create("unrelated-active", "message", {}, {})
        self.assertEqual(len(self.store.list()), 1)
        metrics = self.store.discovery_metrics()
        self.assertEqual(metrics["active_index_entries"], 1)
        self.assertEqual(metrics["stat_calls"], 2,
                         "only the active row should be statted and read")
        refreshed = self.store.update(first["id"], observation={"late": "metadata"})
        self.assertEqual(refreshed["terminal_at"], terminal_at)

    def test_recovery_does_not_recreate_a_removed_state_root(self):
        state_root = self.root / "removed-state"
        state_root.mkdir()
        store = obligations.ObligationStore(state_root)
        store.create("before-removal", "message", {}, {})
        moved = state_root.with_name("removed-state-held")
        state_root.rename(moved)

        self.assertFalse(store.ensure_directory())
        with self.assertRaises(obligations.ObligationError):
            store.create("after-removal", "message", {}, {})
        self.assertFalse(state_root.exists())

    def test_runner_duty_state_refuses_a_replaced_state_root(self):
        state_root = self.root / "duty-state"
        state_root.mkdir()
        store = obligations.ObligationStore(state_root)
        self.assertTrue(store.ensure_directory())
        identity = obligations.state_root_identity(state_root)
        self.assertIsNotNone(identity)
        obligations.write_runner_duty_state(
            state_root, "probe", {"last_pass_ns": 1},
            expected_root_identity=identity)
        self.assertTrue((state_root / "peer-steward" / "runner-duties"
                         / "probe.json").is_file())

        moved = state_root.with_name("duty-state-held")
        state_root.rename(moved)
        state_root.mkdir(mode=0o700)
        (state_root / "peer-steward").mkdir(mode=0o700)
        with self.assertRaises(obligations.ObligationError):
            obligations.write_runner_duty_state(
                state_root, "replacement", {}, expected_root_identity=identity)
        self.assertEqual(list((state_root / "peer-steward").iterdir()), [])

    def test_recovery_request_carries_the_observed_state_root_identity(self):
        observed = self.root / "peer-ledger"
        observed.mkdir()
        with mock.patch.object(obligations, "peer_state_root", return_value=observed), \
                mock.patch.object(obligations.subprocess, "Popen") as popen:
            self.assertTrue(obligations.request_obligation_recovery())
        env = popen.call_args.kwargs["env"]
        info = os.stat(observed)
        self.assertEqual(env[obligations.STATE_ROOT_IDENTITY_ENV],
                         f"{info.st_dev}:{info.st_ino}")

    def test_lifecycle_initializer_creates_one_root_beneath_an_existing_parent(self):
        parent = self.root / "existing-parent"
        parent.mkdir()
        state_root = parent / "state"
        store = obligations.ObligationStore(state_root, allow_state_root_creation=True)

        self.assertTrue(store._initialize_state_root_for_producer(create_parents=False))
        self.assertTrue(state_root.is_dir())
        self.assertEqual(state_root.stat().st_mode & 0o777, 0o700)
        self.assertTrue(store._state_root_identity_is_current())
        self.assertTrue(store.ensure_directory())

    def test_lifecycle_initializer_refuses_missing_parent_and_replaced_root(self):
        missing_root = self.root / "missing-parent" / "state"
        missing = obligations.ObligationStore(
            missing_root, allow_state_root_creation=True)
        self.assertFalse(missing._initialize_state_root_for_producer(create_parents=False))
        self.assertFalse(missing_root.parent.exists())

        state_root = self.root / "observed-state"
        state_root.mkdir()
        observed = obligations.ObligationStore(
            state_root, allow_state_root_creation=True)
        moved = state_root.with_name("observed-state-held")
        state_root.rename(moved)
        state_root.mkdir(mode=0o700)

        self.assertFalse(observed._initialize_state_root_for_producer(create_parents=False))
        self.assertFalse(observed.ensure_directory())
        with self.assertRaises(obligations.ObligationError):
            observed.create("replacement-must-stay-empty", "message", {}, {})
        self.assertEqual(list(state_root.iterdir()), [])
        self.assertEqual(list(moved.iterdir()), [])

    def test_terminal_retention_is_due_bounded_and_preserves_live_work(self):
        now = time.time()
        old_ids = []
        for index in range(20):
            duty_id = f"old-readiness-{index:02d}"
            duty = self.store.create(duty_id, "readiness-observation",
                {"consumer": {"pid": 2_000_000_000 + index,
                              "pid_start": "1"}}, {})
            terminal = self.store.update(duty["id"], state="complete",
                                         result="consumer-exited")
            record_path = self.store._record_path(duty["id"])
            persisted = json.loads(record_path.read_text(encoding="utf-8"))
            persisted["terminal_at"] = now - 2 * 86400
            record_path.write_text(json.dumps(persisted), encoding="utf-8")
            self.assertEqual(terminal["state"], "complete")
            old_ids.append(duty_id)

        pending = self.store.create("old-active", "message", {}, {})
        unknown = self.store.create("old-unknown", "registered-batch", {}, {})
        self.store.update(unknown["id"], state="unknown", observer_error="unavailable")
        with mock.patch.object(obligations.time, "monotonic", return_value=0.0):
            result = self.store.prune_terminal_obligations(now=now)
        # The time budget, not a fixed count, ends the pass: all 20 go at once.
        self.assertEqual(result["removed"], 20)
        self.assertFalse(result["backlog"])
        self.assertEqual(sum(self.store.get(duty_id) is None for duty_id in old_ids), 20)
        self.assertEqual(self.store.prune_terminal_obligations(now=now)["status"], "not-due")
        self.assertIsNotNone(self.store.get(pending["id"]))
        self.assertEqual(self.store.get(unknown["id"])["state"], "unknown")

        deadline_ids = []
        for index in range(2):
            duty_id = f"deadline-readiness-{index:02d}"
            duty = self.store.create(duty_id, "readiness-observation",
                                     {"consumer": {"pid": 2_000_000_100 + index,
                                                    "pid_start": "1"}}, {})
            self.store.update(duty["id"], state="complete", result="consumer-exited")
            record_path = self.store._record_path(duty["id"])
            persisted = json.loads(record_path.read_text(encoding="utf-8"))
            persisted["terminal_at"] = now - 2 * 86400
            record_path.write_text(json.dumps(persisted), encoding="utf-8")
            deadline_ids.append(duty_id)

        with mock.patch.object(obligations.time, "monotonic",
                               side_effect=(0.0, 0.0, 0.05)) as clock:
            deadline_pass = self.store.prune_terminal_obligations(
                now=now + 3600, time_budget=0.05)
        self.assertEqual(clock.call_count, 3)
        self.assertEqual(deadline_pass["examined"], 1)
        self.assertEqual(deadline_pass["removed"], 1)
        self.assertEqual(deadline_pass["cursor"], deadline_ids[0] + ".json")
        self.assertTrue(deadline_pass["backlog"])
        self.assertIsNone(self.store.get(deadline_ids[0]))
        self.assertIsNotNone(self.store.get(deadline_ids[1]))

        # A backlog is caught up on the very next call, not after the 300 s rest.
        with mock.patch.object(obligations.time, "monotonic", return_value=0.0):
            resumed = self.store.prune_terminal_obligations(now=now + 3601)
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(resumed["removed"], 1)
        self.assertFalse(resumed["backlog"])
        self.assertEqual(resumed["cursor"], "")
        self.assertEqual(self.store.prune_terminal_obligations(now=now + 3602)["status"],
                         "not-due")
        self.assertIsNone(self.store.get(deadline_ids[1]))
        self.assertIsNotNone(self.store.get(pending["id"]))
        self.assertEqual(self.store.get(unknown["id"])["state"], "unknown")

    def _age_readiness(self, duty_id, age_seconds, now):
        path = self.store._record_path(duty_id)
        persisted = json.loads(path.read_text(encoding="utf-8"))
        persisted["terminal_at"] = now - age_seconds
        path.write_text(json.dumps(persisted), encoding="utf-8")

    def test_retention_skips_young_terminal_records_without_locking(self):
        now = time.time()
        for index in range(5):
            duty = self.store.create(f"young-{index}", "readiness-observation",
                                     {"consumer": {"pid": 2_000_000_200 + index,
                                                    "pid_start": "1"}}, {})
            self.store.update(duty["id"], state="complete", result="consumer-exited")
        self.store.create("live-pending", "message", {}, {})
        with mock.patch.object(self.store, "_lock", wraps=self.store._lock) as locked:
            result = self.store.prune_terminal_obligations(now=now)
        self.assertEqual(locked.call_count, 0)
        self.assertEqual(result["removed"], 0)
        self.assertEqual(result["examined"], 6)
        self.assertFalse(result["backlog"])
        for index in range(5):
            self.assertIsNotNone(self.store.get(f"young-{index}"))

    def test_retention_rest_pass_does_not_reread_unchanged_records(self):
        now = time.time()
        ids = []
        for index in range(4):
            duty = self.store.create(f"memo-{index}", "readiness-observation",
                                     {"consumer": {"pid": 2_000_000_400 + index,
                                                    "pid_start": "1"}}, {})
            self.store.update(duty["id"], state="complete", result="consumer-exited")
            ids.append(duty["id"])
        first = self.store.prune_terminal_obligations(now=now)
        self.assertEqual((first["removed"], first["backlog"]), (0, False))

        with mock.patch.object(obligations, "_read_record",
                               wraps=obligations._read_record) as reads:
            again = self.store.prune_terminal_obligations(now=now + 301)
        self.assertEqual(again["status"], "complete")
        self.assertEqual(again["examined"], 4)
        self.assertEqual(reads.call_count, 0)

        # A replaced record is read again; the untouched ones are not.
        path = self.store._record_path(ids[0])
        persisted = json.loads(path.read_text(encoding="utf-8"))
        persisted["observation"] = {"touched": True}
        replacement = path.with_name(path.name + ".new")
        replacement.write_text(json.dumps(persisted), encoding="utf-8")
        os.replace(replacement, path)
        with mock.patch.object(obligations, "_read_record",
                               wraps=obligations._read_record) as reads:
            changed = self.store.prune_terminal_obligations(now=now + 602)
        self.assertEqual(changed["removed"], 0)
        self.assertEqual(reads.call_count, 1)

        # Past the retention deadline the remembered records are pruned.
        later = self.store.prune_terminal_obligations(now=now + 602 + 2 * 86400)
        self.assertEqual(later["removed"], 4)
        for duty_id in ids:
            self.assertIsNone(self.store.get(duty_id))
        self.assertEqual(self.store._retention_memo, {})

    def test_retention_reads_legacy_cursor_without_backlog(self):
        now = time.time()
        duty = self.store.create("legacy-cursor-old", "readiness-observation",
                                 {"consumer": {"pid": 2_000_000_300, "pid_start": "1"}}, {})
        self.store.update(duty["id"], state="complete", result="consumer-exited")
        self._age_readiness(duty["id"], 2 * 86400, now)
        cursor = self.store.root / "retention.cursor"
        last = int(now * 1_000_000_000)
        cursor.write_text(json.dumps({"last_pass_ns": last, "cursor": "zzz.json"}) + "\n",
                          encoding="utf-8")
        due = self.store.prune_terminal_obligations(now=now + 10)
        self.assertEqual(due["status"], "not-due")
        self.assertFalse(due["backlog"])
        self.assertEqual(due["cursor"], "zzz.json")
        self.assertIsNotNone(self.store.get(duty["id"]))
        resumed = self.store.prune_terminal_obligations(now=now + 301)
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(resumed["removed"], 1)
        self.assertIsNone(self.store.get(duty["id"]))
        saved = json.loads(cursor.read_text(encoding="utf-8"))
        self.assertIs(saved["backlog"], False)

    def _fresh_rebuild_store(self, complete=40, pending=3):
        for index in range(pending):
            self.store.create(f"rb-pending-{index:03d}", "message", {},
                              {"ref": "%032x" % index})
        for index in range(complete):
            duty = self.store.create(f"rb-done-{index:03d}", "message", {},
                                     {"ref": "%032x" % (1000 + index)})
            self.store.update(duty["id"], state="complete")
        active = self.store.root / "active"
        (active / ".rebuild").write_text("rebuild\n", encoding="utf-8")
        return active

    def _direct_active_ids(self):
        found = set()
        for path in self.store.root.glob("*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            if self.store._active_record(record):
                found.add(record["id"])
        return found

    def _index_ids(self):
        return {path.name for path in (self.store.root / "active").iterdir()
                if not path.name.startswith(".")}

    @staticmethod
    def _gone_pid():
        pid = 4_190_000
        while os.path.exists(f"/proc/{pid}"):
            pid += 1
        return pid

    def test_rebuild_finishes_past_an_empty_marker_of_a_gone_writer(self):
        active = self._fresh_rebuild_store()
        marker = active / (".pending-%d-281641292-%012x" % (self._gone_pid(), 0xabc))
        marker.write_bytes(b"")
        reader = obligations.ObligationStore(self.root)
        reader.reset_discovery_metrics()
        rows = reader.list()
        self.assertEqual(reader.discovery_metrics()["active_full_scans"], 1)
        self.assertFalse(marker.exists())
        self.assertFalse((active / ".rebuild").exists())
        self.assertEqual({row["id"] for row in rows}, self._direct_active_ids())
        self.assertEqual(self._index_ids(), self._direct_active_ids())
        reader.reset_discovery_metrics()
        reader.list()
        self.assertEqual(reader.discovery_metrics()["active_full_scans"], 0)

    def test_empty_marker_of_a_live_writer_stays_live(self):
        active = self._fresh_rebuild_store()
        start = obligations._proc_start_for_store(os.getpid())
        live = active / (".pending-%d-%s-%012x" % (os.getpid(), start, 1))
        unknown = active / (".pending-%d-unknown-%012x" % (os.getpid(), 2))
        live.write_bytes(b"")
        unknown.write_bytes(b"")
        reader = obligations.ObligationStore(self.root)
        reader.reset_discovery_metrics()
        reader.list()
        self.assertTrue(live.exists())
        self.assertTrue(unknown.exists())
        self.assertTrue((active / ".rebuild").exists())
        self.assertEqual(reader.discovery_metrics()["active_full_scans"], 0)

    def test_pending_name_writer_gone_judges_only_the_known_shape(self):
        gone = obligations._pending_name_writer_gone
        self.assertFalse(gone(".pending-abc"))
        self.assertFalse(gone(".pending-1-2-3-4"))
        self.assertFalse(gone(".pending-%d-unknown-ab" % os.getpid()))
        start = obligations._proc_start_for_store(os.getpid())
        self.assertFalse(gone(".pending-%d-%s-ab" % (os.getpid(), start)))
        self.assertTrue(gone(".pending-%d-1-ab" % self._gone_pid()))
        # Same assumption as the content check: an unreadable /proc entry
        # (start time None) counts as an ended writer.
        with mock.patch.object(obligations, "_proc_start_for_store", return_value=None):
            self.assertTrue(gone(".pending-%d-%s-ab" % (os.getpid(), start)))

    def test_failed_pending_write_leaves_no_marker(self):
        duty = self.store.create("pw-fail", "message", {}, {"ref": "%032x" % 7})
        active = self.store.root / "active"
        with mock.patch.object(obligations.ObligationStore, "_write_active_marker",
                               side_effect=OSError(errno.ENOSPC, "no space")):
            with self.assertRaises(OSError):
                self.store.update(duty["id"], observation={"tick": 1})
        self.assertEqual([n.name for n in active.iterdir()
                          if n.name.startswith(".pending-")], [])
        self.assertTrue((active / ".rebuild").exists())

    def test_rebuild_finishes_while_lock_files_appear(self):
        active = self._fresh_rebuild_store()
        reader = obligations.ObligationStore(self.root)
        real_collect = reader._rebuild_collect
        calls = []

        def collect_with_new_lock(root_fd):
            if not calls:
                # What a peer's first ``_lock`` does to the folder, without the
                # index lock this very rebuild is holding.
                os.close(os.open("fresh-lock-only.lock", os.O_CREAT | os.O_RDWR,
                                 0o600, dir_fd=root_fd))
            calls.append(1)
            return real_collect(root_fd)

        reader._rebuild_collect = collect_with_new_lock
        reader.reset_discovery_metrics()
        rows = reader.list()
        self.assertEqual({row["id"] for row in rows}, self._direct_active_ids())
        self.assertFalse((active / ".rebuild").exists())
        root_fd = os.open(self.store.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assertEqual(reader._read_active_generation(
                os.open(active, os.O_RDONLY | os.O_DIRECTORY)),
                reader._root_generation(root_fd))
        finally:
            os.close(root_fd)
        reader._rebuild_collect = real_collect
        reader.reset_discovery_metrics()
        again = reader.list()
        self.assertEqual(reader.discovery_metrics()["active_full_scans"], 0)
        self.assertEqual({row["id"] for row in again}, self._direct_active_ids())
        self.assertEqual(self._index_ids(), self._direct_active_ids())

    def test_rebuild_rereads_a_record_changed_during_the_scan(self):
        active = self._fresh_rebuild_store(complete=10, pending=4)
        reader = obligations.ObligationStore(self.root)
        real_collect = reader._rebuild_collect
        calls = []

        def collect_and_change(root_fd):
            result = real_collect(root_fd)
            if not calls:
                calls.append(1)
                # Outside the index lock: one active record becomes complete,
                # another disappears (a prune-style unlink).
                path = self.store._record_path("rb-pending-000")
                record = json.loads(path.read_text(encoding="utf-8"))
                record["state"] = "complete"
                temporary = path.with_name(".swap.tmp")
                temporary.write_text(json.dumps(record), encoding="utf-8")
                os.replace(temporary, path)
                self.store._record_path("rb-pending-001").unlink()
            return result

        reader._rebuild_collect = collect_and_change
        reader.reset_discovery_metrics()
        rows = reader.list()
        metrics = reader.discovery_metrics()
        self.assertEqual({row["id"] for row in rows}, {"rb-pending-002", "rb-pending-003"})
        self.assertLessEqual(metrics["active_rebuild_reads"] - 14, 2)
        self.assertEqual(metrics["active_rebuild_rechecks"], 2)
        self.assertFalse((active / ".rebuild").exists())
        reader._rebuild_collect = real_collect
        self.assertEqual(self._index_ids(), {"rb-pending-002", "rb-pending-003"})

    def test_rebuild_stays_marked_when_records_keep_changing(self):
        active = self._fresh_rebuild_store(complete=5, pending=3)
        reader = obligations.ObligationStore(self.root)
        real_collect = reader._rebuild_collect
        serial = []

        def collect_always_different(root_fd):
            result = real_collect(root_fd)
            serial.append(1)
            name, signature = next(iter(sorted(result.items())))
            result[name] = signature[:2] + (signature[2] + len(serial),) + signature[3:]
            return result

        reader._rebuild_collect = collect_always_different
        rows = reader.list()
        self.assertTrue((active / ".rebuild").exists())
        self.assertEqual({row["id"] for row in rows}, self._direct_active_ids())

    def test_repeated_rebuild_reads_only_changed_records(self):
        active = self._fresh_rebuild_store(complete=50, pending=2)
        reader = obligations.ObligationStore(self.root)
        reader.list()
        self.assertFalse((active / ".rebuild").exists())
        (active / ".rebuild").write_text("rebuild\n", encoding="utf-8")
        self.store.update("rb-pending-000", state="complete")
        (active / ".rebuild").write_text("rebuild\n", encoding="utf-8")
        reader.reset_discovery_metrics()
        rows = reader.list()
        metrics = reader.discovery_metrics()
        self.assertEqual(metrics["active_full_scans"], 1)
        self.assertEqual(metrics["active_rebuild_reads"], 1)
        self.assertEqual({row["id"] for row in rows}, {"rb-pending-001"})
        self.assertFalse((active / ".rebuild").exists())

    def test_index_matches_store_under_concurrent_writers(self):
        for index in range(12):
            self.store.create(f"cc-seed-{index:02d}", "message", {},
                              {"ref": "%032x" % index})
        self.store.list()
        stop = threading.Event()
        errors = []

        def writer(tag):
            mine = obligations.ObligationStore(self.root)
            serial = 0
            try:
                while not stop.is_set():
                    serial += 1
                    duty_id = f"cc-{tag}-{serial:04d}"
                    kind = "retire" if serial % 3 == 0 else "message"
                    mine.create(duty_id, kind, {}, {"ref": "%032x" % (serial + 5000 * (tag == "b"))}
                                if kind == "message" else {"target": duty_id})
                    os.close(mine._lock(f"cc-lock-{tag}-{serial:04d}"))
                    if serial % 2:
                        if kind == "retire":
                            mine.update(duty_id, state="complete", result="normal-exit")
                            mine.update(duty_id, observation={"terminal_followup": "complete"})
                        else:
                            mine.update(duty_id, state="complete")
            except Exception as exc:  # surfaced by the main thread
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(tag,), daemon=True)
                   for tag in ("a", "b")]
        reader = obligations.ObligationStore(self.root)
        for thread in threads:
            thread.start()
        loops = 0
        full_scans = 0
        deadline = time.monotonic() + 0.5
        try:
            while time.monotonic() < deadline:
                reader.reset_discovery_metrics()
                reader.begin_read_pass()
                try:
                    rows = reader.list()
                finally:
                    reader.end_read_pass()
                ids = {row["id"] for row in rows}
                for seed in range(12):
                    self.assertIn(f"cc-seed-{seed:02d}", ids)
                full_scans += reader.discovery_metrics()["active_full_scans"]
                loops += 1
        finally:
            stop.set()
            for thread in threads:
                thread.join(10)
        self.assertEqual(errors, [])
        self.assertGreater(loops, 3)
        self.assertLessEqual(full_scans, max(1, loops // 2 + 1))
        final = {row["id"] for row in reader.list()}
        self.assertEqual(final, self._direct_active_ids())
        self.assertEqual(self._index_ids(), self._direct_active_ids())

    def test_pruned_registered_delivery_source_does_not_reaccept_a_duty(self):
        from types import SimpleNamespace
        import dispatch_pending_delivery as pending
        from harness_capabilities import parent_completion

        jobs = self.root / "dispatch" / "jobs.log"
        jobs.parent.mkdir()
        jobs.touch()
        attempt, storage, delivery_id = "att-pruned", "parent-storage", "delivery-pruned"
        carrier = parent_completion("codex")["carrier"]
        digest, revision = "d" * 64, "row-revision"
        metadata = {
            "attempt_id": attempt, "parent_completion_delivery": carrier,
            "parent_sid": storage, "delivery_intent": "1", "delivery_id": delivery_id,
            "delivery_receipt_digest": digest, "delivery_row_revision": revision,
        }
        row = SimpleNamespace(status="done", metadata=metadata, attempt_id=attempt)
        terminal = {"delivery_id": delivery_id, "recipient_kind": carrier,
                    "attempt_ids": [attempt], "state": "acked",
                    "receipt_digest": digest, "row_revisions": {attempt: revision}}
        with mock.patch("dispatch_completion_join.current_attempt_row", return_value=row), \
             mock.patch("dispatch_seat_handover.effective_parent", return_value="sid-parent"), \
             mock.patch("dispatch_pending_delivery.read", return_value=terminal), \
             mock.patch("dispatch_pending_delivery.received_ack_identity", return_value={}), \
             mock.patch.object(obligations, "ensure_normal_runner") as ensure, \
             mock.patch.object(obligations.ObligationStore, "create", autospec=True) as create:
            self.assertTrue(obligations.retain_registered_completion(
                jobs, attempt, "sid-parent", carrier))
        create.assert_not_called()
        ensure.assert_not_called()

        tomb = pending.tombstone_path(pending.record_path(jobs.parent, storage, delivery_id))
        tomb.parent.mkdir(parents=True, exist_ok=True)
        tomb.write_text(json.dumps({
            "schema": pending.PRUNE_TOMBSTONE_SCHEMA,
            "delivery_id": delivery_id,
            "recipient_digest": "wrong-recipient",
            "attempt_ids": [attempt],
            "parent_attempt_id": "att-parent",
            "terminal_state": "expired",
        }), encoding="utf-8")
        with mock.patch("dispatch_completion_join.current_attempt_row", return_value=row), \
             mock.patch("dispatch_seat_handover.effective_parent", return_value="sid-parent"), \
             mock.patch("dispatch_pending_delivery.read", return_value=None), \
             mock.patch.object(obligations, "ensure_normal_runner") as ensure, \
             mock.patch.object(obligations.ObligationStore, "create", autospec=True) as create:
            self.assertTrue(obligations.retain_registered_completion(
                jobs, attempt, "sid-parent", carrier))
        create.assert_called_once()
        ensure.assert_called_once()

        tomb.write_text(json.dumps({
            "schema": pending.PRUNE_TOMBSTONE_SCHEMA,
            "delivery_id": delivery_id,
            "recipient_digest": pending.recipient_digest(storage),
            "attempt_ids": [attempt],
            "parent_attempt_id": "att-parent",
            "terminal_state": "expired",
        }), encoding="utf-8")
        with mock.patch("dispatch_completion_join.current_attempt_row", return_value=row), \
             mock.patch("dispatch_seat_handover.effective_parent", return_value="sid-parent"), \
             mock.patch("dispatch_pending_delivery.read", return_value=None), \
             mock.patch.object(obligations, "ensure_normal_runner") as ensure, \
             mock.patch.object(obligations.ObligationStore, "create", autospec=True) as create:
            self.assertTrue(obligations.retain_registered_completion(
                jobs, attempt, "sid-parent", carrier))
        create.assert_not_called()
        ensure.assert_not_called()

    def test_runner_pass_shares_discovery_but_next_pass_observes_external_rewrite(self):
        duty = self.store.create("pass-snapshot", "retire", {}, {"target": "pane"})
        self.store.begin_read_pass()
        self.assertEqual(self.store.list(states={"pending"}, kinds={"retire"})[0]["id"], duty["id"])
        path = self.store._record_path(duty["id"])
        raw = path.read_text(encoding="utf-8")
        path.write_text(raw.replace('"state":"pending"', '"state":"unknown"'), encoding="utf-8")
        self.assertEqual(self.store.list(states={"pending"}, kinds={"retire"})[0]["id"], duty["id"])
        self.store.end_read_pass()
        self.assertEqual(self.store.list(states={"pending"}, kinds={"retire"}), [])
        self.assertEqual(self.store.list(states={"unknown"}, kinds={"retire"})[0]["state"], "unknown")

    def test_has_active_answers_like_a_fast_active_list_without_copying(self):
        self.assertFalse(self.store.has_active())
        self.store.create("active-retire", "retire", {}, {"target": "pane"})
        self.store.create("active-message", "message", {}, {})
        for kinds in (None, {"retire"}, {"message", "run-notice"}, {"registered-batch"}):
            self.assertEqual(
                self.store.has_active(kinds=kinds),
                bool(self.store.list(kinds=kinds, fast_active_only=True)), kinds)
        self.assertFalse(self.store.has_active(kinds={"registered-batch", "run-notice"}))
        self.store.begin_read_pass()
        try:
            self.store.list()  # the pass's snapshot; has_active never copies what it selects
            with mock.patch.object(obligations.copy, "deepcopy",
                                   side_effect=AssertionError("copied")):
                self.assertTrue(self.store.has_active())
                self.assertTrue(self.store.has_active(kinds={"retire"}))
        finally:
            self.store.end_read_pass()
        self.store.update("active-retire", state="complete", result="normal-exit")
        self.store.update("active-retire", observation={"terminal_followup": "complete"})
        self.store.update("active-message", state="cancelled")
        self.assertFalse(self.store.has_active())

    def test_has_active_never_makes_a_fast_read_the_pass_snapshot(self):
        # A fast-only read skips the active index's rebuild checks, so it must not
        # stand in for the full recovery read a later list of the same pass takes.
        self.store.create("active-retire", "retire", {}, {"target": "pane"})
        with mock.patch.object(self.store, "_discover", wraps=self.store._discover) as discover:
            self.assertTrue(self.store.has_active())  # outside a pass: active markers only
            self.assertTrue(discover.call_args.kwargs["fast_active_only"])
            self.store.begin_read_pass()
            try:
                self.assertTrue(self.store.has_active())
                # Inside a pass the snapshot it leaves is the full read ...
                self.assertFalse(discover.call_args.kwargs["fast_active_only"])
                # ... which the pass's later list and checks share.
                self.assertEqual(len(self.store.list()), 1)
                self.assertTrue(self.store.has_active(kinds={"retire"}))
            finally:
                self.store.end_read_pass()
        self.assertEqual(discover.call_count, 2)

    def test_skip_unchanged_preserves_default_revision_updates(self):
        duty = self.store.create("message-noop", "message", {}, {})
        observation = {"ref": "r" * 32, "reason": "target-identity-changed"}
        updated = self.store.update(duty["id"], state="unknown", observation=observation)

        same = self.store.update(duty["id"], state="unknown", observation=observation,
                                 skip_unchanged=True)
        self.assertEqual(same, updated)

        default_update = self.store.update(duty["id"], state="unknown", observation=observation)
        self.assertEqual(default_update["revision"], updated["revision"] + 1)
        self.assertGreaterEqual(default_update["updated_at"], updated["updated_at"])

    def test_completed_retire_remains_active_only_while_its_followup_is_pending(self):
        duty = self.store.create("retire-followup", "retire", {"pane": "w1:p1"},
                                 {"target": "fixture"})
        self.store.update(duty["id"], state="complete", result="target-already-gone",
                          cleanup="complete", observation={"phase": "complete"})
        self.assertEqual([row["id"] for row in self.store.list()], [duty["id"]])
        self.store.update(duty["id"], observation={"phase": "complete",
                          "terminal_followup": "complete"})
        self.assertEqual(self.store.list(), [])

    def test_message_receipt_requires_matching_ref_recipient_and_body_digest(self):
        ref, digest = "a" * 32, "b" * 64
        recipient = {"harness": "codex", "session_id": "sid-recipient"}
        identity = {"server": "default", "pane": "", **recipient}
        duty = self.store.create("message-" + ref, "message", identity,
                                 {"ref": ref, "body_digest": digest,
                                  "to": dict(recipient)})
        received = self._exact_received(ref, digest, recipient)
        generic = {key: value for key, value in received.items()
                   if key != "exact_receiver_receipt"}
        self.assertFalse(self.store.acknowledge_message_receipt(
            duty["id"], generic, recipient))

        self.assertFalse(self.store.acknowledge_message_receipt(
            duty["id"], {**received, "ref": "c" * 32}, recipient))
        self.assertFalse(self.store.acknowledge_message_receipt(
            duty["id"], {**received, "body_sha256": "d" * 64}, recipient))
        self.assertFalse(self.store.acknowledge_message_receipt(
            duty["id"], received, {"harness": "codex", "session_id": "foreign"}))
        self.assertEqual(self.store.get(duty["id"])["state"], "pending")

        self.assertTrue(self.store.acknowledge_message_receipt(duty["id"], received, recipient))
        settled = self.store.get(duty["id"])
        self.assertEqual((settled["state"], settled["result"], settled["delivery"]),
                         ("complete", "received", "acknowledged"))

    def test_cancelled_message_keeps_late_exact_receipt_without_reopening(self):
        ref, digest = "e" * 32, "f" * 64
        recipient = {"harness": "claude", "session_id": "sid-late", "name": "late"}
        identity = {"server": "default", "pane": "w1:p1", **recipient}
        duty = self.store.create("message-" + ref, "message", identity,
                                 {"ref": ref, "body_digest": digest,
                                  "to": dict(recipient)})
        pending = {"ref": ref, "body_sha256": digest, "state": "queued",
                   "to": dict(recipient)}
        evidence = {"kind": "recipient-session-absent", "server": "default",
                    "harness": "claude", "session_id": "sid-late",
                    "census_complete": True, "session_absent": True,
                    "census_endpoint": "default"}
        cancelled = self.store.cancel_message_delivery(
            duty["id"], expected_revision=duty["revision"], ref=ref,
            body_digest=digest, identity=identity, message=pending, evidence=evidence)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertIsNone(cancelled["result"])
        self.assertEqual(cancelled["delivery"], "failed")

        stale = self.store.update_message_checkpoint(
            duty["id"], expected_revision=duty["revision"], state="unknown",
            observation={"ref": ref, "reason": "stale-runner-checkpoint"})
        self.assertEqual(stale["state"], "cancelled")

        received = self._exact_received(ref, digest, recipient, received_at=456.0)
        self.assertTrue(self.store.acknowledge_message_receipt(duty["id"], received, recipient))
        late = self.store.get(duty["id"])
        self.assertEqual((late["state"], late["result"], late["delivery"]),
                         ("cancelled", None, "acknowledged"))
        self.assertEqual(late["observation"]["reason"], "recipient-session-absent")
        self.assertIn("terminal_evidence", late["observation"])
        self.assertEqual(late["observation"]["receiver_receipt"]["ref"], ref)

    def test_native_ended_evidence_rechecks_exact_recipient_and_cancels(self):
        ref, digest = "5" * 32, "6" * 64
        recipient = {"harness": "claude", "session_id": "sid-native-ended", "name": "worker"}
        identity = {"server": "default", "pane": "", **recipient}
        duty = self.store.create("message-" + ref, "message", identity,
                                 {"ref": ref, "body_digest": digest, "to": dict(recipient)})
        pending = {"ref": ref, "body_sha256": digest, "state": "pending", "to": dict(recipient)}
        evidence = {"kind": "recipient-session-ended", "server": "default",
                    "harness": "claude", "session_id": recipient["session_id"],
                    "lifetime": "ended", "recipient_binding":
                        {"recipient": dict(recipient), "watches": []}}
        from fleet.collectors import steward
        with mock.patch.object(steward, "session_liveness", return_value="ended") as proof:
            cancelled = self.store.cancel_message_delivery(
                duty["id"], expected_revision=duty["revision"], ref=ref,
                body_digest=digest, identity=identity, message=pending, evidence=evidence)
        self.assertEqual(cancelled["state"], "cancelled")
        proof.assert_called_once_with("claude", recipient["session_id"], agents=())
        self.assertEqual(cancelled["observation"]["reason"], "recipient-session-ended")

    def test_unknown_native_lifetime_does_not_cancel_the_message(self):
        ref, digest = "7" * 32, "8" * 64
        recipient = {"harness": "codex", "session_id": "sid-native-unknown"}
        identity = {"server": "default", "pane": "", **recipient}
        duty = self.store.create("message-" + ref, "message", identity,
                                 {"ref": ref, "body_digest": digest, "to": dict(recipient)})
        pending = {"ref": ref, "body_sha256": digest, "state": "pending", "to": dict(recipient)}
        evidence = {"kind": "recipient-session-ended", "server": "default",
                    "harness": "codex", "session_id": recipient["session_id"],
                    "lifetime": "ended", "recipient_binding":
                        {"recipient": dict(recipient), "watches": []}}
        from fleet.collectors import steward
        with mock.patch.object(steward, "session_liveness", return_value="unknown"):
            current = self.store.cancel_message_delivery(
                duty["id"], expected_revision=duty["revision"], ref=ref,
                body_digest=digest, identity=identity, message=pending, evidence=evidence)
        self.assertEqual(current["state"], "pending")

    def test_receipt_wins_over_a_stale_terminal_cancellation(self):
        ref, digest = "1" * 32, "2" * 64
        recipient = {"harness": "codex", "session_id": "sid-race"}
        identity = {"server": "default", "pane": "", **recipient}
        duty = self.store.create("message-" + ref, "message", identity,
                                 {"ref": ref, "body_digest": digest,
                                  "to": dict(recipient)})
        received = self._exact_received(ref, digest, recipient, received_at=789.0)
        self.assertTrue(self.store.acknowledge_message_receipt(duty["id"], received, recipient))

        stale = {"ref": ref, "body_sha256": digest, "state": "queued", "to": dict(recipient)}
        evidence = {"kind": "recipient-session-absent", "server": "default",
                    "harness": "codex", "session_id": "sid-race",
                    "census_complete": True, "session_absent": True,
                    "census_endpoint": "default"}
        result = self.store.cancel_message_delivery(
            duty["id"], expected_revision=duty["revision"], ref=ref,
            body_digest=digest, identity=identity, message=stale, evidence=evidence)
        self.assertEqual((result["state"], result["result"], result["delivery"]),
                         ("complete", "received", "acknowledged"))

    def test_exact_ack_and_terminal_cancel_race_preserves_receipt_without_reopening(self):
        ref, digest = "3" * 32, "4" * 64
        recipient = {"harness": "codex", "session_id": "sid-race-both"}
        identity = {"server": "default", "pane": "", **recipient}
        duty = self.store.create("message-" + ref, "message", identity,
                                 {"ref": ref, "body_digest": digest,
                                  "to": dict(recipient), "refs": []})
        received = self._exact_received(ref, digest, recipient, received_at=987.0)
        pending = {"ref": ref, "body_sha256": digest, "state": "queued",
                   "to": dict(recipient), "refs": []}
        evidence = {"kind": "recipient-session-absent", "server": "default",
                    "harness": recipient["harness"], "session_id": recipient["session_id"],
                    "census_complete": True, "session_absent": True,
                    "census_endpoint": "default"}
        barrier = threading.Barrier(3)
        outcomes = []

        def acknowledge():
            barrier.wait(timeout=3)
            outcomes.append(self.store.acknowledge_message_receipt(
                duty["id"], received, recipient))

        def cancel():
            barrier.wait(timeout=3)
            outcomes.append(self.store.cancel_message_delivery(
                duty["id"], expected_revision=duty["revision"], ref=ref,
                body_digest=digest, identity=identity, message=pending, evidence=evidence))

        threads = [threading.Thread(target=acknowledge), threading.Thread(target=cancel)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=3)
        for thread in threads:
            thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(outcomes), 2)
        latest = self.store.get(duty["id"])
        self.assertIn(latest["state"], {"complete", "cancelled"})
        self.assertEqual(latest["delivery"], "acknowledged")
        self.assertEqual(latest["result"], "received" if latest["state"] == "complete" else None)
        self.assertEqual(latest["observation"]["receiver_receipt"]["ref"], ref)

    def test_inherited_batch_lease_requires_flock_and_exact_observer_row(self):
        from types import SimpleNamespace

        jobs = self.jobs
        jobs.parent.mkdir(parents=True, exist_ok=True)
        jobs.touch(exist_ok=True)
        args = SimpleNamespace(
            jobs=jobs, sealed_batch_id="sealed-lease-fixture",
            parent_attempt_id="att-lease-parent", parent_session_id=None,
            attempt_id=["att-lease-child"], control_socket=None, queue_socket=None,
            thread_id=None, interval=1.0, timeout=30.0,
        )
        duty_id, _record = batch_obligations.create(args)
        lease_path = batch_obligations._root(jobs) / (duty_id + ".lease")
        lease_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lease_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            self.assertIsNone(batch_obligations.acquire(jobs, duty_id, fd))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(batch_obligations.acquire(jobs, duty_id, fd), fd)
            claimed = batch_obligations.update_for_observer(
                jobs, duty_id, fd, claim=True, reason="observing")
            self.assertIsNotNone(claimed)
            self.assertTrue(batch_obligations.observer_owns_current(jobs, duty_id, fd))

            batch_obligations.update(jobs, duty_id, state="unknown",
                                     observer={"pid": 1, "pid_start": "1"})
            before = batch_obligations.read(jobs, duty_id)
            self.assertFalse(batch_obligations.observer_owns_current(jobs, duty_id, fd))
            self.assertIsNone(batch_obligations.update_for_observer(
                jobs, duty_id, fd, claim=True,
                expected_observer={"pid": os.getpid(),
                                   "pid_start": batch_obligations._pid_start(os.getpid())},
                reason="replacement-race"))
            self.assertIsNone(batch_obligations.update_for_observer(
                jobs, duty_id, fd, state="complete", reason="stale-observer"))
            self.assertEqual(batch_obligations.read(jobs, duty_id), before)
        finally:
            batch_obligations.release(fd, lease_path)

        reused = os.open(jobs, os.O_RDONLY)
        try:
            self.assertIsNone(batch_obligations.acquire(jobs, duty_id, reused))
            batch_obligations.release(reused, lease_path)
            os.fstat(reused)
        finally:
            os.close(reused)

    def test_post_spawn_record_failure_keeps_child_lease_locked(self):
        from types import SimpleNamespace

        jobs = self.jobs
        jobs.parent.mkdir(parents=True, exist_ok=True)
        jobs.touch(exist_ok=True)
        args = SimpleNamespace(
            jobs=jobs, sealed_batch_id="sealed-spawn-failure",
            parent_attempt_id="att-spawn-parent", parent_session_id=None,
            attempt_id=["att-spawn-child"], control_socket=None, queue_socket=None,
            thread_id=None, interval=1.0, timeout=30.0,
        )
        duty_id, _record = batch_obligations.create(args)
        lease_path = batch_obligations._root(jobs) / (duty_id + ".lease")
        real_popen = subprocess.Popen
        children = []

        def launch_child(_command, **kwargs):
            child = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
            children.append(child)
            return child

        try:
            with mock.patch.object(obligations, "service_script",
                                   return_value=(Path("/fixture/sidecar.py"), {}, None)), \
                 mock.patch.object(batch_obligations, "_jobs_paths", return_value=[jobs]), \
                 mock.patch.object(batch_obligations, "_resume_owner_settlements",
                                   return_value=[]), \
                 mock.patch.object(batch_obligations, "_write",
                                   side_effect=batch_obligations.BatchObligationError(
                                       "simulated-record-update-failure")), \
                 mock.patch.object(batch_obligations.subprocess, "Popen",
                                   side_effect=launch_child):
                self.assertEqual(batch_obligations.ensure_observers(jobs), 0)

            self.assertEqual(len(children), 1)
            probe = os.open(lease_path, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)

            children[0].terminate()
            children[0].wait(timeout=5)
            probe = os.open(lease_path, os.O_RDWR)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)
            finally:
                os.close(probe)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    def test_retry_handoff_keeps_the_lease_with_the_successor(self):
        from types import SimpleNamespace

        jobs = self.jobs
        jobs.parent.mkdir(parents=True, exist_ok=True)
        jobs.touch(exist_ok=True)
        args = SimpleNamespace(
            jobs=jobs, sealed_batch_id="sealed-handoff",
            parent_attempt_id="att-handoff-parent", parent_session_id=None,
            attempt_id=["att-handoff-child"], control_socket=None, queue_socket=None,
            thread_id=None, interval=1.0, timeout=30.0,
        )
        duty_id, _record = batch_obligations.create(args)
        lease_path = batch_obligations._root(jobs) / (duty_id + ".lease")
        fd = batch_obligations.acquire(jobs, duty_id)
        self.assertIsNotNone(fd)
        child = None
        children = []
        try:
            self.assertIsNotNone(batch_obligations.update_for_observer(
                jobs, duty_id, fd, claim=True, reason="observing"))
            real_popen = subprocess.Popen

            def launch_child(_command, **kwargs):
                probe = os.open(batch_obligations._record_path(jobs, duty_id).with_suffix(".update.lock"), os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(probe)
                process = real_popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
                children.append(process)
                return process

            with mock.patch.object(obligations, "service_script",
                                   return_value=(Path("/fixture/sidecar.py"), {}, None)), \
                 mock.patch.object(batch_obligations.subprocess, "Popen",
                                   side_effect=launch_child):
                self.assertTrue(batch_obligations.handoff_observer(
                    jobs, duty_id, fd))
            child = children[0]
            owner = batch_obligations.read(jobs, duty_id)["observer"]
            self.assertEqual(owner["pid"], child.pid)
            self.assertTrue(owner["pid_start"].isdecimal())
            self.assertTrue(batch_obligations._fd_holds_lease(fd, lease_path))

            os.close(fd)
            fd = None
            probe = os.open(lease_path, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)

            child.terminate()
            child.wait(timeout=5)
            probe = os.open(lease_path, os.O_RDWR)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)
            finally:
                os.close(probe)
        finally:
            if fd is not None:
                batch_obligations.release(fd, lease_path)
            if child is not None and child.poll() is None:
                child.kill()
                child.wait(timeout=5)

    def test_current_runner_starts_once_while_legacy_runner_lock_is_held(self):
        self.store.create("message-reconnect", "message", {"session_id": "parent"},
                          {"ref": "a" * 32})
        with (self.store.root / "runner.lock").open("w") as legacy, \
             mock.patch.object(obligations.subprocess, "Popen") as spawn:
            fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(obligations.ensure_runner(self.root))
            spawn.assert_called_once()
            argv = spawn.call_args.args[0]
            self.assertEqual(argv[-2:], ["--state-root", str(self.root)])
            with (self.store.root / obligations.RUNNER_LOCK_NAME).open("w") as current:
                fcntl.flock(current, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(obligations.ensure_runner(self.root))
                spawn.assert_called_once()

    def test_the_shared_runner_does_not_inherit_the_starting_workers_attempt_tag(self):
        self.store.create("message-reconnect", "message", {"session_id": "parent"},
                          {"ref": "a" * 32})
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": "att-starting-worker", "HEARTING_FIXTURE_KEPT": "1"}), \
             mock.patch.object(obligations.subprocess, "Popen") as spawn, \
             mock.patch.object(obligations, "_RUNNERS", []):
            self.assertTrue(obligations.ensure_runner(self.root))
        env = spawn.call_args.kwargs["env"]
        self.assertNotIn("AGENT_DISPATCH_ATTEMPT_ID", env)   # else the worker's own process count holds its row open
        self.assertEqual(env.get("HEARTING_FIXTURE_KEPT"), "1")

    def test_retire_lock_waits_for_legacy_and_releases_after_processing_error(self):
        self.store.root.mkdir(parents=True)
        with (self.store.root / "runner.lock").open("w") as legacy:
            fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with obligations.legacy_runner_lock(self.store) as acquired:
                self.assertFalse(acquired)
        with self.assertRaisesRegex(RuntimeError, "fixture"):
            with obligations.legacy_runner_lock(self.store) as acquired:
                self.assertTrue(acquired)
                raise RuntimeError("fixture")
        with obligations.legacy_runner_lock(self.store) as acquired:
            self.assertTrue(acquired)

    def test_create_is_idempotent_and_keeps_body_out_of_duty_record(self):
        intent = {"ref": "a" * 32, "body_digest": "b" * 64}
        identity = {"server": "fixture-server", "pane": "w1:p7", "session_id": "sid-1"}
        first = self.store.create("message-" + "a" * 32, "message", identity, intent)
        again = self.store.create("message-" + "a" * 32, "message", identity, intent)
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(first["intent"], again["intent"])
        self.assertNotIn("text", first["intent"])

    def test_only_a_new_duty_wakes_the_runner_and_only_once_it_can_be_read(self):
        import shared_readiness
        seen = []

        def wake(root):
            with (self.store.root / "message-new.lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the producer holds no lock over its wake
            seen.append((root, [duty["id"] for duty in obligations.ObligationStore(
                self.store.state_root).list(fast_active_only=True)]))

        with mock.patch.object(shared_readiness, "wake_runner", side_effect=wake):
            for _ in range(2):
                self.store.create("message-new", "message", {"session_id": "sid-1"}, {"ref": "a" * 32})
            with self.assertRaisesRegex(obligations.ObligationError, "intent-conflict"):
                self.store.create("message-new", "message", {"session_id": "sid-2"}, {"ref": "a" * 32})
        self.assertEqual(seen, [(self.store.root, ["message-new"])])

    def test_immutable_identity_conflict_is_refused(self):
        self.store.create("retire-1", "retire", {"pane": "w1:p1"}, {"target": "worker"})
        with self.assertRaisesRegex(obligations.ObligationError, "intent-conflict"):
            self.store.create("retire-1", "retire", {"pane": "w1:p2"}, {"target": "worker"})

    def test_result_is_immutable_across_later_transport_updates(self):
        self.store.create("batch-1", "registered-batch", {"parent": "att-parent"},
                          {"attempt_ids": ["att-child"]})
        self.store.update("batch-1", result="succeeded", delivery="pending")
        updated = self.store.update("batch-1", observation={"reason": "receiver-unavailable"},
                                    delivery="pending")
        self.assertEqual(updated["result"], "succeeded")
        with self.assertRaisesRegex(obligations.ObligationError, "result-conflict"):
            self.store.update("batch-1", result="failed")

    def test_ordinary_pane_without_registry_row_is_valid_native_evidence(self):
        from peer_read_context import PeerReadContext

        jobs = self.root / "dispatch" / "jobs.log"
        work, state = obligations.bound_work_for_pane(
            "w1:p4", "codex", "thread-1", jobs=jobs)
        self.assertEqual((work, state), ((), "observed"))
        shared_work, shared_state = obligations.bound_work_for_pane(
            "w1:p4", "codex", "thread-1", jobs=jobs,
            read_context=PeerReadContext(registry_append_only=True),
            registry_append_only=True)
        self.assertEqual((shared_work, shared_state), ((), "observed"),
                         "a shared read context preserves a freshly observed absence")
        ready = obligations.pane_readiness(
            server="fixture-server", pane="w1:p4", harness="codex",
            session_id="thread-1", pid_birth="pid:9@start:4",
            identity_verified=True, native_turn="idle",
            bound_work=work, bindings_state=state,
        )
        self.assertEqual((ready.state, ready.scope, ready.outcome),
                         ("ready", "native-turn", None))

    def notice_transfer(self, harness="codex", *, member_count=1, suffix="", referenced=False):
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep
        import session_notice
        peer = peer_steward.peer_message
        sid = "notice-" + harness + suffix
        records, duties = [], []
        for index in range(member_count):
            with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
                record = _legacy_notice(harness, sid, key=f"notice:{sid}:{index}",
                    subject="completed", text="finished", jobs=self.jobs)
            duty = next(duty for duty in self.store.list(kinds={"session-notice"})
                        if duty["intent"]["identity"]["delivery_id"] == record["delivery_id"])
            records.append(pending.claim(self.root, sid, record["delivery_id"],
                claim_owner="retained-rewake:" + duty["id"], lease_seconds=30, jobs=self.jobs))
            duties.append(duty)
        recipient = {"harness": harness, "session_id": sid}
        producer = {"schema": "session-notice-runtime-v1", "duty_id": duties[0]["id"],
            "jobs": str(self.jobs), "recipient": recipient,
            "records": [{"duty_id": duty["id"], "storage_sid": sid,
                "delivery_id": record["delivery_id"], "receipt_digest": record["receipt_digest"]}
                for record, duty in zip(records, duties)]}
        refs = [value for record, duty in zip(records, duties)
                for value in (duty["id"], record["delivery_id"])]
        body = sweep.delivery_context([(self.root, [dict(record, **{sweep.STORAGE_KEY: sid,
            sweep.IDENTITY_KEY: pending.received_ack_identity(record, sid, record["delivery_id"])})
            for record in records])])
        with mock.patch.object(peer, "_reference_access_evidence_valid", return_value=referenced):
            _text, ref = peer.prepare_peer_message(body + ("\n" + "padding " * 400 if referenced else ""),
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}, recipient,
                defer=True, refs=refs, producer_binding=producer)
        if referenced:
            self.assertIsNotNone(peer._read_pending(ref).get("body_ref"))
        return ref, recipient, records, duties

    def test_session_notice_row_is_settled_once_every_exact_dispatch_record_is_terminal(self):
        """A runtime notice the hook delivered (its own transcript ACK), the steward check
        retired (rejected) or that expired is no longer a pending peer message; one still
        open or one whose binding does not match stays pending."""
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        for harness in ("claude", "codex", "opencode"):
            for how in ("acked", "rejected", "expired", "open", "digest-mismatch"):
                with self.subTest(harness=harness, how=how):
                    ref, recipient, records, _duties = self.notice_transfer(
                        harness, member_count=2, suffix=f"-settle-{how}")
                    sid = recipient["session_id"]
                    row = peer._read_pending(ref)
                    self.assertEqual((row["state"], len(peer.pending_messages(recipient))), ("pending", 1))
                    for record in records if how != "open" else ():
                        did = record["delivery_id"]
                        if how == "acked":
                            pending.ack_received(
                                self.root, sid, did, acked_by="hook-transcript",
                                expected_identity=pending.received_ack_identity(record, sid, did))
                        elif how == "rejected":
                            pending.reject_claimed(self.root, sid, did, claim_owner=record["claim_owner"],
                                                   reason="notice-obligation-resolved")
                        elif how == "expired":
                            path = pending.record_path(self.root, sid, did)
                            raw = json.loads(path.read_text())
                            raw["state"] = "expired"
                            path.write_text(json.dumps(raw))
                    if how == "digest-mismatch":
                        pending.ack_received(
                            self.root, sid, records[0]["delivery_id"], acked_by="hook-transcript",
                            expected_identity=pending.received_ack_identity(
                                records[0], sid, records[0]["delivery_id"]))
                        path = pending.record_path(self.root, sid, records[1]["delivery_id"])
                        raw = json.loads(path.read_text())
                        raw["state"] = "acked"
                        raw["receipt_digest"] = "0" * 64
                        path.write_text(json.dumps(raw))
                    settled = how in {"acked", "rejected", "expired"}
                    self.assertEqual(peer._registered_delivery_settled(peer._read_pending(ref)), settled)
                    self.assertEqual(len(peer.pending_messages(recipient)), 0 if settled else 1)
                    self.assertEqual(peer._read_pending(ref)["state"], "pending")  # nothing rewritten

    def _native_first_write(self, ref, recipient, *, before=None):
        """Both actual transport boundaries; a native mock invokes before_add."""
        peer = peer_steward.peer_message
        writes = []
        if recipient["harness"] == "claude":
            reservation = peer.reserve_pending_herdr(ref, recipient)
            if before:
                before()
            if peer.begin_pending_write(reservation, recipient=recipient) is not None:
                writes.append(ref)
        else:
            def native(*args, **kwargs):
                if not kwargs["allow_add"]:
                    return {"status": "pending"}
                if before:
                    before()
                kwargs["before_add"]()
                writes.append(kwargs["message"])
                return {"status": "pending"}
            with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value=self.root / "native.sock"), \
                 mock.patch("codex_queue_delivery.send_at_least_once", side_effect=native):
                peer.deliver_pending_codex(ref)
        return writes

    def test_route_free_first_write_checks_all_members_at_both_native_boundaries(self):
        import dispatch_pending_delivery as pending
        for harness in ("claude", "codex"):
            for count in (1, 4, 8):
                for index in range(count):
                    for mutation in ("owner", "identity", "fence", "expired-unrenewed", "renew", "terminal"):
                        with self.subTest(harness=harness, count=count, index=index, mutation=mutation):
                            suffix = f"-{count}-{index}-{mutation}"
                            ref, recipient, records, duties = self.notice_transfer(
                                harness, member_count=count, suffix=suffix)
                            record, sid = records[index], recipient["session_id"]
                            did = record["delivery_id"]
                            def change():
                                if mutation == "owner":
                                    pending.release_claim(self.root, sid, did, claim_owner=record["claim_owner"])
                                    pending.claim(self.root, sid, did, claim_owner="other-carrier", lease_seconds=30,
                                                  jobs=self.jobs, retry_context="new-carrier")
                                elif mutation == "fence":
                                    pending.prepare_submission_fence(self.root, sid, did,
                                        claim_owner=record["claim_owner"],
                                        expected_identity=pending.submission_fence_identity(record, sid))
                                elif mutation == "terminal":
                                    pending.ack_received(self.root, sid, did,
                                        expected_identity=pending.received_ack_identity(record, sid, did),
                                        acked_by="other-exact-receipt")
                                else:
                                    path = pending.record_path(self.root, sid, did)
                                    raw = json.loads(path.read_text())
                                    if mutation == "identity":
                                        raw["route_node"] = "replacement-node"
                                    else:
                                        raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                                    path.write_text(json.dumps(raw))
                            # Refusing/no-op renewal cannot authorize an expired write.
                            renew = pending.renew_unsubmitted_claim
                            with mock.patch.object(pending, "renew_unsubmitted_claim",
                                    side_effect=(lambda *a, **k: record) if mutation == "expired-unrenewed" else renew) as renewal:
                                writes = self._native_first_write(ref, recipient, before=change)
                            self.assertEqual(len(writes), int(mutation == "renew"))
                            fresh = pending.read(self.root, sid, did)
                            if mutation == "renew":
                                self.assertEqual(renewal.call_count, 1)
                                self.assertGreater(fresh["claim_deadline_ns"], time.monotonic_ns())
                                self.assertEqual(fresh["attempts"], record["attempts"])
                            if mutation == "owner":
                                self.assertEqual(fresh["claim_owner"], "other-carrier")
                            if mutation != "terminal":
                                self.assertNotEqual(fresh["state"], "acked")

    def test_original_body_identity_is_used_by_both_receipt_paths_for_all_fields(self):
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        changes = {"delivery_id": "delivery-replacement", "recipient_digest": "a" * 64,
            "recipient_kind": "claude-parent-runtime", "session_generation": "replacement",
            "session_generation_supported": "1", "attempt_ids": ["att-replacement"],
            "parent_attempt_id": "att-replacement", "route_id": "rt-replacement",
            "route_node": "replacement-node", "row_revisions": {"att-replacement": "new"},
            "lineage": ["replacement"]}
        for producer in ("notice", "registered"):
            for referenced in (False, True):
                for field, value in changes.items():
                    with self.subTest(producer=producer, referenced=referenced, field=field):
                        suffix = f"-{producer}-{int(referenced)}-{field}"
                        if producer == "notice":
                            ref, recipient, records, _ = self.notice_transfer(
                                member_count=4, suffix=suffix, referenced=referenced)
                        else:
                            # A long real registered group uses the same verified payload reader.
                            with mock.patch.object(peer, "_reference_access_evidence_valid", return_value=referenced):
                                ref, recipient, records, _ = self.registered_transfer(
                                    member_count=24 if referenced else 2, suffix=suffix)
                            self.assertEqual(bool(peer._read_pending(ref).get("body_ref")), referenced)
                        did, sid = records[0]["delivery_id"], recipient["session_id"]
                        wire = peer._read_pending(ref)["text"]
                        path = pending.record_path(self.root, sid, did)
                        raw = json.loads(path.read_text()); raw[field] = value
                        path.write_text(json.dumps(raw))
                        self.assertEqual(peer.receive_peer_message(wire, recipient), 0)
                        if field in {"delivery_id", "recipient_digest", "attempt_ids"}:
                            # These address fields also bind the existing store sidecar.
                            with self.assertRaises(pending.PendingDeliveryError):
                                pending.read(self.root, sid, did)
                            fresh = json.loads(path.read_text())
                        else:
                            fresh = pending.read(self.root, sid, did)
                        self.assertEqual(fresh["receipt_digest"], records[0]["receipt_digest"])
                        self.assertNotEqual(fresh["state"], "acked")
                        # One replacement cannot discard the other exact original receipts.
                        self.assertTrue(all(pending.read(self.root, sid, member["delivery_id"])["state"] == "acked"
                                            for member in records[1:]))

    def test_exact_original_receipt_survives_lease_owner_lineage_and_ack_write_failure(self):
        import dispatch_pending_delivery as pending
        import session_tidy
        peer = peer_steward.peer_message
        for producer in ("notice", "registered"):
            for harness in ("claude", "codex"):
                for referenced in (False, True):
                    with self.subTest(producer=producer, harness=harness, referenced=referenced):
                        suffix = f"-receipt-{producer}-{harness}-{int(referenced)}"
                        if producer == "notice":
                            ref, recipient, records, _ = self.notice_transfer(
                                harness, member_count=4, suffix=suffix, referenced=referenced)
                        else:
                            with mock.patch.object(peer, "_reference_access_evidence_valid", return_value=referenced):
                                ref, recipient, records, _ = self.registered_transfer(
                                    harness, member_count=24 if referenced else 2, suffix=suffix)
                        sid = recipient["session_id"]
                        wire = peer._read_pending(ref)["text"]
                        seal = peer._transfer_path(ref).read_bytes()
                        session_tidy._append_ledger_entry(session_tidy.Seat("pane", suffix),
                            dict(event="succession", source="tidy-clear", harness=harness,
                                 sid=sid + "-successor", **{"from": {"harness": harness, "sid": sid}}, ts=1))
                        for record in records:
                            path = pending.record_path(self.root, sid, record["delivery_id"])
                            raw = json.loads(path.read_text())
                            raw.update(claim_owner="new-holder", claim_deadline_ns=time.monotonic_ns() - 1)
                            path.write_text(json.dumps(raw))
                        # A real unavailable global graph is irrelevant to a historical exact receipt.
                        ledger = session_tidy.state_root() / "sessions" / (suffix + ".jsonl")
                        ledger.parent.mkdir(parents=True, exist_ok=True); ledger.write_text("{bad}\n")
                        with mock.patch.object(pending, "ack_received", side_effect=OSError("ACK write unavailable")):
                            self.assertEqual(peer.receive_peer_message(wire, recipient), 0)
                        received = peer._read_pending(ref)
                        self.assertEqual(received["state"], "received")
                        self.assertEqual(received["text"], wire)
                        self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "claimed"
                                            for r in records))
                        with mock.patch.object(peer, "prepare_peer_message", side_effect=AssertionError("resend")):
                            self.assertTrue(peer._ack_registered_delivery(received))
                        self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "acked"
                                            for r in records))
                        self.assertEqual(peer._transfer_path(ref).read_bytes(), seal)
                        ledger.unlink()  # Own isolated error fixture only.

    def test_registered_24_member_body_rechecks_each_member_in_actual_native_callback(self):
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        for index in range(24):
            with self.subTest(index=index):
                ref, recipient, records, _ = self.registered_transfer(member_count=24, suffix=f"-native-{index}")
                record, sid = records[index], recipient["session_id"]
                def change():
                    path = pending.record_path(self.root, sid, record["delivery_id"])
                    raw = json.loads(path.read_text()); raw["route_node"] = "replacement-node"
                    path.write_text(json.dumps(raw))
                self.assertEqual(self._native_first_write(ref, recipient, before=change), [])
                self.assertEqual(peer._read_pending(ref)["state"], "pending")
        ref, recipient, records, _ = self.registered_transfer(member_count=24, suffix="-native-positive")
        self.assertEqual(len(self._native_first_write(ref, recipient)), 1)
        self.assertEqual(peer._read_pending(ref)["state"], "queued")
        self.assertEqual(self._native_first_write(ref, recipient), [])
        wire = peer._read_pending(ref)["text"]
        self.assertEqual(peer.receive_peer_message(wire, recipient), 0)
        self.assertTrue(all(pending.read(self.root, recipient["session_id"], r["delivery_id"])["state"] == "acked"
                            for r in records))

    def test_route_free_runner_releases_only_original_unsubmitted_group_claims(self):
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep
        import session_notice
        from types import SimpleNamespace
        for index in range(4):
            for mutation in ("identity", "owner", "fence", "lease", "terminal"):
                with self.subTest(index=index, mutation=mutation):
                    sid = f"runner-{index}-{mutation}"
                    with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
                        records = [_legacy_notice("claude", sid, key=f"runner:{sid}:{n}",
                                   subject="done", text="completed", jobs=self.jobs) for n in range(4)]
                    duties = [duty for duty in self.store.list(kinds={"session-notice"})
                              if duty["intent"]["identity"]["storage_sid"] == sid]
                    changed = records[index]["delivery_id"]
                    captured = {}
                    real_render = sweep.delivery_context
                    def render(groups):
                        record = pending.read(self.root, sid, changed)
                        if mutation == "owner":
                            pending.release_claim(self.root, sid, changed, claim_owner=record["claim_owner"])
                            pending.claim(self.root, sid, changed, claim_owner="other-carrier", lease_seconds=30,
                                          jobs=self.jobs, retry_context="new-owner")
                        elif mutation == "terminal":
                            pending.ack_received(self.root, sid, changed,
                                expected_identity=pending.received_ack_identity(record, sid, changed),
                                acked_by="already-exact")
                        elif mutation == "fence":
                            pending.prepare_submission_fence(self.root, sid, changed,
                                claim_owner=record["claim_owner"],
                                expected_identity=pending.submission_fence_identity(record, sid))
                        else:
                            path = pending.record_path(self.root, sid, changed)
                            raw = json.loads(path.read_text())
                            raw.update({"route_node": "replacement-node"} if mutation == "identity" else
                                       {"claim_deadline_ns": time.monotonic_ns() - 1})
                            path.write_text(json.dumps(raw))
                        path = pending.record_path(self.root, sid, changed)
                        captured["bytes"] = path.read_bytes()
                        return real_render(groups)
                    agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:pNotice",
                              "agent_session": {"value": sid}}]}}
                    with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                            returncode=0, stdout=json.dumps(agents))), \
                         mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", sid)), \
                         mock.patch.object(sweep, "delivery_context", side_effect=render), \
                         mock.patch.object(peer_steward, "cmd_prompt") as prompt:
                        peer_steward._resume_session_notice_obligations(duties, self.store)
                    prompt.assert_not_called()
                    self.assertEqual(pending.record_path(self.root, sid, changed).read_bytes(), captured["bytes"])
                    self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "pending"
                                        for r in records if r["delivery_id"] != changed))

    def test_notice_group_recovers_at_current_holder_on_the_next_normal_pass(self):
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep
        import session_notice
        import session_tidy as tidy
        from types import SimpleNamespace
        peer = peer_steward.peer_message
        sid, successor = "next-pass-original", "next-pass-current"
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            records = [_legacy_notice("claude", sid, key=f"recovery:{n}", subject="done",
                       text="finished", jobs=self.jobs) for n in range(4)]
        duties = self.store.list(kinds={"session-notice"})
        real_render = sweep.delivery_context
        def redirect(groups):
            tidy._append_ledger_entry(tidy.Seat("pane", "next-pass"),
                dict(event="succession", source="tidy-clear", harness="claude", sid=successor,
                     **{"from": {"harness": "claude", "sid": sid}}, ts=1))
            return real_render(groups)
        def inventory(target):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"result": {"agents": [{
                "agent": "claude", "pane_id": "w1:pRecovery", "agent_session": {"value": target}}]}}))
        with mock.patch.object(peer_steward.subprocess, "run", return_value=inventory(sid)), \
             mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", sid)), \
             mock.patch.object(sweep, "delivery_context", side_effect=redirect), \
             mock.patch.object(peer_steward, "cmd_prompt") as prompt:
            peer_steward._resume_session_notice_obligations(duties, self.store)
        prompt.assert_not_called()
        sent = []
        def courier(args, *, expected_recipient, on_prepared, producer_binding):
            self.assertEqual(expected_recipient, ("claude", successor))
            wire, ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                {"harness": "claude", "session_id": successor}, defer=True,
                refs=args.ref, producer_binding=producer_binding)
            on_prepared(ref)
            sent.append(ref)
            self.assertEqual(peer.receive_peer_message(wire, {"harness": "claude", "session_id": successor}), 0)
            return 0
        with mock.patch.object(peer_steward.subprocess, "run", return_value=inventory(successor)), \
             mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", successor)), \
             mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
            peer_steward._resume_session_notice_obligations(self.store.list(kinds={"session-notice"}), self.store)
        self.assertEqual(len(sent), 1)
        self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "acked" for r in records))
        self.assertFalse((self.root / "pending-delivery" / pending.recipient_digest(successor)).exists())

    def test_prepared_notice_group_recovers_after_later_handover_without_mutating_old_transfer(self):
        import dispatch_pending_delivery as pending
        import session_tidy as tidy
        from types import SimpleNamespace
        peer = peer_steward.peer_message
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.root)
        ref, recipient, records, duties = self.notice_transfer("claude", member_count=4, suffix="-retarget")
        sid, successor = recipient["session_id"], "retargeted-current-holder"
        seal = peer._transfer_path(ref).read_bytes()
        for record, duty in zip(records, duties):
            pending.mark_sent_ambiguous(self.root, sid, record["delivery_id"], claim_owner=record["claim_owner"])
            self.store.update(duty["id"], observation={"transfer_ref": ref})
        tidy._append_ledger_entry(tidy.Seat("pane", "prepared-retarget"),
            dict(event="succession", source="tidy-clear", harness="claude", sid=successor,
                 **{"from": {"harness": "claude", "sid": sid}}, ts=1))
        for record in records:
            path = pending.record_path(self.root, sid, record["delivery_id"])
            raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
            path.write_text(json.dumps(raw))
        sent = []
        def courier(args, *, expected_recipient, on_prepared, producer_binding):
            self.assertEqual(expected_recipient, ("claude", successor))
            wire, new_ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                {"harness": "claude", "session_id": successor}, defer=True,
                refs=args.ref, producer_binding=producer_binding)
            on_prepared(new_ref); sent.append(new_ref)
            self.assertEqual(peer.receive_peer_message(wire, {"harness": "claude", "session_id": successor}), 0)
            return 0
        agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:pRetarget",
                  "agent_session": {"value": successor}}]}}
        with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(agents))), \
             mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", successor)), \
             mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
            peer_steward._resume_session_notice_obligations(self.store.list(kinds={"session-notice"}), self.store)
        self.assertEqual(len(sent), 1)
        self.assertNotEqual(sent[0], ref)
        self.assertEqual(peer._transfer_path(ref).read_bytes(), seal)
        self.assertEqual(peer._read_pending(ref)["state"], "pending")
        self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "acked" for r in records))

    def test_a_notice_whose_turn_died_unread_holds_back_no_other_and_moves_with_the_session(self):
        """The shell typed a notice in and the turn died before the model replied. It is not typed there again, the
        session's next notice still goes, and a session that took over is given the unread one too."""
        import dispatch_pending_delivery as pending
        import session_tidy as tidy
        from types import SimpleNamespace
        peer = peer_steward.peer_message
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.root)
        home = self.root / "claude-home"
        self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}))
        # A real runner would settle the notice beside the test, on the transcript it has at that moment.
        self.enterContext(mock.patch.object(obligations, "ensure_normal_runner", return_value=False))
        (home / "projects" / "p").mkdir(parents=True)
        for moved in (False, True):
            with self.subTest(moved=moved):
                ref, recipient, records, duties = self.notice_transfer("claude", suffix=f"-dead-{moved}")
                sid, did = recipient["session_id"], records[0]["delivery_id"]
                holder = f"after-{sid}" if moved else sid
                transcript = home / "projects" / "p" / f"{sid}.jsonl"
                transcript.touch()
                pending.mark_sent_ambiguous(self.root, sid, did, claim_owner=records[0]["claim_owner"])
                self.store.update(duties[0]["id"], observation={"transfer_ref": ref})
                text = peer._read_pending(ref)["text"]
                self.assertEqual(peer.receive_peer_message(text, recipient), 0)
                self.assertEqual(pending.read(self.root, sid, did)["state"], "sent-ambiguous")
                said = lambda kind, content, **more: json.dumps({  # noqa: E731
                    "type": kind, "sessionId": sid, "message": {"content": content}, **more}) + "\n"
                transcript.write_text(said("user", text) + said("assistant", "limit", isApiErrorMessage=True))
                path = pending.record_path(self.root, sid, did)
                raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                path.write_text(json.dumps(raw))
                later = _legacy_notice("claude", sid, key=f"later:{sid}", subject="done", text="next", jobs=self.jobs)
                if moved:
                    tidy._append_ledger_entry(tidy.Seat("pane", "dead-turn"),
                        dict(event="succession", source="tidy-clear", harness="claude", sid=holder,
                             **{"from": {"harness": "claude", "sid": sid}}, ts=1))
                sent = []
                def courier(args, *, expected_recipient, on_prepared, producer_binding):
                    self.assertEqual(expected_recipient, ("claude", holder))
                    sent.extend(row["delivery_id"] for row in producer_binding["records"])
                    _wire, new_ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                        {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                        {"harness": "claude", "session_id": holder}, defer=True, refs=args.ref,
                        producer_binding=producer_binding)
                    on_prepared(new_ref)
                    return 0
                agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:pDead",
                          "agent_session": {"value": holder}}]}}
                mine = lambda: [duty for duty in self.store.list(kinds={"session-notice"})  # noqa: E731
                                if duty["intent"]["identity"]["storage_sid"] == sid]
                with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=json.dumps(agents))), \
                     mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", holder)), \
                     mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
                    peer_steward._resume_session_notice_obligations(mine(), self.store)
                    self.assertEqual(sorted(sent), sorted([later["delivery_id"], *([did] if moved else [])]))
                    if not moved:
                        with transcript.open("a") as handle:
                            handle.write(said("assistant", "read"))
                        peer_steward._resume_session_notice_obligations(mine(), self.store)
                        self.assertEqual((pending.read(self.root, sid, did)["state"], len(sent)), ("acked", 1))

    def test_prepared_retarget_holds_group_for_changed_owner_fence_identity_or_live_lease(self):
        import dispatch_pending_delivery as pending
        import session_tidy as tidy
        from types import SimpleNamespace
        peer = peer_steward.peer_message
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.root)
        for mutation in ("owner", "fence", "identity", "queued", "unverified", "live-lease"):
            with self.subTest(mutation=mutation):
                ref, recipient, records, duties = self.notice_transfer("claude", member_count=4,
                                                                      suffix="-held-" + mutation)
                sid, successor = recipient["session_id"], "current-" + mutation
                last = max(records, key=lambda value: value["delivery_id"])
                for record, duty in zip(records, duties):
                    if mutation == "fence" and record["delivery_id"] == last["delivery_id"]:
                        # Fence the add while live, then retain it after expiry.
                        pending.prepare_submission_fence(self.root, sid, last["delivery_id"],
                            claim_owner=last["claim_owner"],
                            expected_identity=pending.submission_fence_identity(last, sid))
                    pending.mark_sent_ambiguous(self.root, sid, record["delivery_id"], claim_owner=record["claim_owner"])
                    self.store.update(duty["id"], observation={"transfer_ref": ref})
                    path = pending.record_path(self.root, sid, record["delivery_id"])
                    raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                    path.write_text(json.dumps(raw))
                tidy._append_ledger_entry(tidy.Seat("pane", "held-" + mutation),
                    dict(event="succession", source="tidy-clear", harness="claude", sid=successor,
                         **{"from": {"harness": "claude", "sid": sid}}, ts=1))
                last = max(records, key=lambda value: value["delivery_id"])
                path = pending.record_path(self.root, sid, last["delivery_id"])
                if mutation in {"queued", "unverified"}:
                    peer._save_pending(dict(peer._read_pending(ref), state=mutation))
                elif mutation == "fence":
                    raw = json.loads(path.read_text()); raw["state"] = "claimed"
                    path.write_text(json.dumps(raw))
                else:
                    raw = json.loads(path.read_text())
                    raw.update({"claim_owner": "other-carrier"} if mutation == "owner" else
                               {"route_node": "replacement-node"} if mutation == "identity" else
                               {"claim_deadline_ns": time.monotonic_ns() + 30_000_000_000})
                    path.write_text(json.dumps(raw))
                protected = path.read_bytes()
                agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:pHeld",
                          "agent_session": {"value": successor}}]}}
                with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=json.dumps(agents))), \
                     mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", successor)), \
                     mock.patch.object(peer_steward, "cmd_prompt") as prompt:
                    peer_steward._resume_session_notice_obligations([self.store.get(d["id"]) for d in duties], self.store)
                prompt.assert_not_called()
                self.assertEqual(path.read_bytes(), protected)
                if mutation == "live-lease":
                    # Earlier claims returned safely to pending can recover normally too.
                    raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                    path.write_text(json.dumps(raw))
                    sent = []
                    def courier(args, *, expected_recipient, on_prepared, producer_binding):
                        wire, new_ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                            {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                            {"harness": "claude", "session_id": successor}, defer=True,
                            refs=args.ref, producer_binding=producer_binding)
                        on_prepared(new_ref); sent.append(new_ref)
                        self.assertEqual(peer.receive_peer_message(wire, {"harness": "claude", "session_id": successor}), 0)
                        return 0
                    with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                            returncode=0, stdout=json.dumps(agents))), \
                         mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", successor)), \
                         mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier), \
                         mock.patch.object(pending.time, "time_ns", return_value=time.time_ns() + 1_000_000_000):
                        peer_steward._resume_session_notice_obligations([self.store.get(d["id"]) for d in duties], self.store)
                    self.assertEqual(len(sent), 1)
                    self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "acked" for r in records))

    def test_native_history_receipts_use_the_same_original_identity_for_both_producers(self):
        import dispatch_pending_delivery as pending
        from types import SimpleNamespace
        peer = peer_steward.peer_message
        for producer in ("notice", "registered"):
            for harness in ("codex", "opencode"):
                for replacement in (False, True):
                    with self.subTest(producer=producer, harness=harness, replacement=replacement):
                        suffix = f"-native-receipt-{producer}-{harness}-{int(replacement)}"
                        if producer == "notice":
                            ref, recipient, records, _ = self.notice_transfer(harness, member_count=4, suffix=suffix)
                        else:
                            ref, recipient, records, _ = self.registered_transfer(harness, suffix=suffix)
                        wire, sid = peer._read_pending(ref)["text"], recipient["session_id"]
                        if harness == "codex":
                            self.assertEqual(len(self._native_first_write(ref, recipient)), 1)
                        else:
                            self.assertEqual(peer.cmd_pending(SimpleNamespace(to_harness=harness, to_session_id=sid,
                                queued=ref, message_id="native-message-" + ref)), 0)
                        path = pending.record_path(self.root, sid, records[0]["delivery_id"])
                        raw = json.loads(path.read_text())
                        if replacement:
                            raw["route_node"] = "replacement-node"
                        else:
                            raw.update(claim_owner="other-holder", claim_deadline_ns=time.monotonic_ns() - 1)
                        path.write_text(json.dumps(raw))
                        if harness == "codex":
                            def consumed(*args, **kwargs):
                                self.assertFalse(kwargs["allow_add"])
                                self.assertTrue(kwargs["require_message_match"])
                                self.assertEqual(kwargs["message"], wire)
                                self.assertEqual(kwargs["client_message_id"], "delivery-peer-" + ref)
                                return {"status": "consumed"}
                            with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value=self.root / "native.sock"), \
                                 mock.patch("codex_queue_delivery.send_at_least_once", side_effect=consumed):
                                self.assertEqual(peer.deliver_pending_codex(ref)["status"], "received")
                        else:
                            with mock.patch.object(peer, "retry_receiver_idle"):
                                self.assertEqual(peer.cmd_pending(SimpleNamespace(to_harness=harness, to_session_id=sid,
                                    received=ref, message_id="native-message-" + ref)), 0)
                        self.assertEqual(peer._read_pending(ref)["receipt"], "exact-native-history")
                        self.assertEqual(pending.read(self.root, sid, records[0]["delivery_id"])["state"] == "acked",
                                         not replacement)
                        self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "acked"
                                            for r in records[1:]))

    def test_receipt_cas_race_terminal_and_missing_original_proof_preserve_responsibility(self):
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        for producer in ("notice", "registered"):
            for mutation in ("identity", "terminal", "missing-proof"):
                with self.subTest(producer=producer, mutation=mutation):
                    suffix = "-cas-" + producer + mutation
                    if producer == "notice":
                        ref, recipient, records, duties = self.notice_transfer(member_count=1, suffix=suffix)
                    else:
                        ref, recipient, records, _ = self.registered_transfer(suffix=suffix)
                        declared = peer._read_pending(ref)["dispatch_notices"]
                        duties = [self.store.get(item["duty_id"]) for item in declared]
                    sid, wire = recipient["session_id"], peer._read_pending(ref)["text"]
                    for duty in duties:
                        self.store.update(duty["id"], observation={"transfer_ref": ref})
                    real_ack = pending.ack_received
                    protected = {}
                    def race(root, storage, delivery_id, **kwargs):
                        self.assertEqual(kwargs["expected_identity"], pending.received_ack_identity(
                            records[0], sid, records[0]["delivery_id"]))
                        path = pending.record_path(root, storage, delivery_id)
                        raw = json.loads(path.read_text())
                        raw.update({"route_node": "replacement-node"} if mutation == "identity" else {"state": "expired"})
                        path.write_text(json.dumps(raw)); protected["path"] = path; protected["bytes"] = path.read_bytes()
                        return real_ack(root, storage, delivery_id, **kwargs)
                    if mutation == "missing-proof":
                        with mock.patch.object(pending, "ack_received", side_effect=OSError("interrupted")):
                            self.assertEqual(peer.receive_peer_message(wire, recipient), 0)
                        peer._save_pending(dict(peer._read_pending(ref), text=None))
                        self.assertFalse(peer._ack_registered_delivery(peer._read_pending(ref)))
                    else:
                        def first_only(root, storage, delivery_id, **kwargs):
                            if delivery_id == records[0]["delivery_id"]:
                                return race(root, storage, delivery_id, **kwargs)
                            return real_ack(root, storage, delivery_id, **kwargs)
                        with mock.patch.object(pending, "ack_received", side_effect=first_only):
                            self.assertEqual(peer.receive_peer_message(wire, recipient), 0)
                        self.assertEqual(protected["path"].read_bytes(), protected["bytes"])
                    # The actual transport and retained owner keep this received ref, without new native I/O.
                    with mock.patch("codex_queue_delivery.send_at_least_once", side_effect=AssertionError("resend")), \
                         mock.patch.object(peer_steward, "cmd_prompt", side_effect=AssertionError("resend")):
                        self.assertEqual(peer.deliver_pending_codex(ref)["status"], "received")
                        if producer == "registered" and mutation != "terminal":
                            peer_steward._resume_registered_obligation(self.store.get(duties[0]["id"]), self.store)
                    if mutation != "terminal":
                        self.assertNotEqual(self.store.get(duties[0]["id"])["state"], "complete")

    def test_a_received_gate_does_not_close_a_later_terminal_completion(self):
        import dispatch_pending_delivery as pending
        from dispatch_recipient_receipt import receipt_marker
        peer = peer_steward.peer_message
        sid, records, duties, metas = self.registered_transfer("claude", prepare=False)
        final, duty, meta = records[0], duties[0], metas[0]
        owner = "retained-rewake:" + duty["id"]
        recipient = {"harness": "claude", "session_id": sid}
        gate_body = {"kind": "completion", "phase": "earlier-gate"}
        gate = pending.create(self.root, recipient_kind="claude-parent-runtime", recipient_key=sid,
            delivery_id="delivery-earlier-gate", session_generation="", session_generation_supported="0",
            attempt_ids=final["attempt_ids"], parent_attempt_id=final["parent_attempt_id"],
            route_id=final["route_id"], route_node=final["route_node"], receipt=gate_body,
            receipt_digest=pending._canonical_receipt_digest(gate_body), row_revisions=final["row_revisions"])
        pending.claim(self.root, sid, gate["delivery_id"], claim_owner=owner, lease_seconds=30, jobs=self.jobs)

        def transfer(record):
            wire, ref = peer.prepare_peer_message(receipt_marker(record, sid),
                {"harness": "claude", "session_id": "courier"}, recipient,
                defer=True, refs=[duty["id"]])
            peer.bind_dispatch_notice(ref, {"duty_id": duty["id"], "jobs": str(self.jobs),
                "attempt_id": meta["attempt_id"], "carrier": "claude-parent-runtime",
                "recipient_sid": sid, "storage_recipient": sid, "delivery_id": record["delivery_id"],
                "receipt_digest": record["receipt_digest"], "claim_owner": owner})
            return wire, ref

        wire, ref = transfer(gate)
        with mock.patch.object(pending, "ack_received", wraps=pending.ack_received) as ack:
            self.assertEqual(peer.receive_peer_message(wire, recipient), 0)
            message = peer._read_pending(ref)
            ack.assert_called_once()
            self.assertEqual(len(list(obligations._registered_delivery_bindings(
                message, roots=[self.root], received_only=True))), 1)
            self.assertTrue(obligations.acknowledge_registered_delivery(message, roots=[self.root]))
            self.assertEqual(self.store.get(duty["id"])["state"], "pending")
            self.assertTrue(obligations.registered_delivery_settled(message, roots=[self.root]))
            ack.reset_mock()
            for invalid in (
                {**message, "ref": "z" * 32},
                {**message, "to": {"harness": "claude", "session_id": "other"}},
                {**message, "to": {"harness": "codex", "session_id": sid}},
                {**message, "dispatch_notice": {**message["dispatch_notice"], "attempt_id": "att-other"}},
                {**message, "dispatch_notice": {**message["dispatch_notice"], "delivery_id": "delivery-missing"}},
                {**message, "dispatch_notice": {**message["dispatch_notice"], "storage_recipient": "other"}},
                {**message, "text": "replacement body"},
            ):
                with self.subTest(invalid=invalid):
                    self.assertFalse(obligations.acknowledge_registered_delivery(invalid, roots=[self.root]))
            self.assertFalse(obligations.acknowledge_registered_delivery(
                message, roots=[self.root / "foreign-artifacts"]))
            self.assertEqual(ack.call_count, 0)
            # Current send authority cannot invalidate an original historical receipt.
            with mock.patch("dispatch_seat_handover._effective", return_value=("successor", "claude")):
                self.assertTrue(obligations.acknowledge_registered_delivery(message, roots=[self.root]))
            self.assertEqual(ack.call_count, 0)

        pending.claim_ready_batch(self.root, sid, final["delivery_id"], claim_owner=owner,
                                  lease_seconds=30, jobs=self.jobs)
        final_wire, final_ref = transfer(final)
        real_update = obligations.ObligationStore.update
        failed_update = {"remaining": 1}
        def update_once(store, duty_id, **kwargs):
            if failed_update["remaining"] and kwargs.get("state") == "complete":
                failed_update["remaining"] -= 1
                raise OSError("simulated duty persistence interruption")
            return real_update(store, duty_id, **kwargs)
        with mock.patch.object(obligations.ObligationStore, "update", autospec=True, side_effect=update_once), \
             mock.patch.object(pending, "ack_received", wraps=pending.ack_received) as ack:
            self.assertEqual(peer.receive_peer_message(final_wire, recipient), 0)
            self.assertEqual(self.store.get(duty["id"])["state"], "pending")
            self.assertEqual(pending.read(self.root, sid, final["delivery_id"])["state"], "acked")
            self.assertTrue(obligations.acknowledge_registered_delivery(peer._read_pending(final_ref),
                                                                      roots=[self.root]))
            self.assertEqual(ack.call_count, 1)
            self.assertEqual(self.store.get(duty["id"])["state"], "complete")


    def test_batch_transfer_is_not_settled_when_one_declared_binding_is_invalid(self):
        terminal = (None, None, None, {"state": "acked"}, None, "sid", "delivery-a")
        message = {"state": "received", "receipt": "exact-peer-ref",
                   "dispatch_notices": [{"delivery_id": "delivery-a"},
                                        {"delivery_id": "delivery-b"}]}
        with mock.patch.object(obligations, "_registered_delivery_bindings",
                               return_value=iter([terminal])):
            self.assertFalse(obligations.registered_delivery_settled(message))

    def test_registered_completion_producer_uses_shared_normal_runner_helper(self):
        from types import SimpleNamespace
        carrier = "fixture-parent-runtime"
        jobs = self.root / "dispatch" / "jobs.log"
        jobs.parent.mkdir()
        row = SimpleNamespace(status="running", metadata={
            "parent_completion_delivery": carrier})
        with mock.patch("dispatch_completion_join.current_attempt_row", return_value=row), \
             mock.patch("dispatch_seat_handover.effective_parent", return_value="sid-parent"), \
             mock.patch("harness_capabilities.parent_completion",
                        return_value={"carrier": carrier}), \
             mock.patch.object(obligations, "ensure_normal_runner") as ensure:
            obligations.retain_registered_completion(
                jobs, "att-fixture", "sid-parent", carrier)
        duty = obligations.ObligationStore(jobs.parent).list()[0]
        self.assertEqual(duty["intent"]["identity"]["attempt_id"], "att-fixture")
        ensure.assert_called_once_with(jobs.parent)

    def test_registered_completion_duty_uses_current_parent_when_caller_sid_is_stale(self):
        from types import SimpleNamespace
        carrier = "fixture-parent-runtime"
        jobs = self.root / "dispatch" / "jobs.log"
        row = SimpleNamespace(status="running", metadata={
            "parent_completion_delivery": carrier})
        with mock.patch("dispatch_completion_join.current_attempt_row", return_value=row), \
             mock.patch("dispatch_seat_handover.effective_parent", return_value="sid-successor"), \
             mock.patch("harness_capabilities.parent_completion",
                        return_value={"carrier": carrier}), \
             mock.patch.object(obligations, "ensure_normal_runner"):
            self.assertTrue(obligations.retain_registered_completion(
                jobs, "att-stale-caller", "sid-original", carrier))
        duty = obligations.ObligationStore(jobs.parent).list(kinds={"registered-batch"})[0]
        self.assertEqual(duty["intent"]["identity"]["session_id"], "sid-successor")

    def test_notice_runtime_binding_carries_per_record_original_storage_identity(self):
        recipient = {"harness": "claude", "session_id": "sid-current"}
        duty = "session-notice-" + "a" * 32
        delivery = "delivery-original"
        producer = {"schema": "session-notice-runtime-v1", "duty_id": duty,
            "jobs": str(self.jobs.resolve()), "records": [{"duty_id": duty,
                "storage_sid": "sid-original", "delivery_id": delivery,
                "receipt_digest": "b" * 64}], "recipient": recipient}
        sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        refs = [duty, delivery]
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "notice_producer_test_peer_message", _HERE / "peer-message.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(module._valid_session_notice_producer_binding(
            producer, sender, recipient, refs))
        self.assertFalse(module._valid_session_notice_producer_binding(
            producer, sender, recipient, [duty]))

    def test_runner_recovers_legacy_notice_and_wakes_exact_lineage_pane(self):
        from types import SimpleNamespace
        import dispatch_pending_delivery as pending
        import session_notice
        env = {"HOME": str(self.root / "home"),
               "XDG_STATE_HOME": str(self.root / "xdg-state"),
               "AGENT_DISPATCH_JOBS": str(self.jobs)}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            record = _legacy_notice("claude", "sid-notice", key="run:legacy",
                subject="compute run", text="finished", jobs=self.jobs)
            store = obligations.ObligationStore(self.jobs.parent)
            sessions = self.root / "xdg-state" / "hearting" / "session-tidy" / "sessions"
            sessions.mkdir(parents=True, exist_ok=True)
            (sessions / "known-seat.jsonl").write_text(
                json.dumps({"event": "start", "harness": "claude", "sid": "sid-notice"}) + "\n")
            (self.root / "jobs.log").write_text(
                "2026-10-24T00:00:00Z\topen\t/w\t/w\tslug\t"
                "attempt_id=att-known,parent_sid=sid-notice,parent_completion_delivery=claude-parent-runtime,"
                "dispatch_depth=1,worker_type=owner,route_id=rt-known,route_hash=sha256:known\n")
            for path in store.root.glob("session-notice-*.json"):
                path.unlink()
            peer_steward._discover_session_notice_duties(store)
            duties = store.list(kinds={"session-notice"})
            sent = []
            def courier(args, *, expected_recipient, on_prepared, producer_binding=None):
                body = Path(args.body_file).read_text(encoding="utf-8")
                sent.append((body, expected_recipient, producer_binding, args.ref))
                on_prepared("a" * 32)
                return 0
            inventory = {"result": {"agents": [{"agent": "claude",
                "agent_session": {"value": "sid-notice"}, "pane_id": "pane-notice"}]}}
            with mock.patch.object(peer_steward, "_herdr_argv", return_value=["herdr"]), \
                 mock.patch.object(peer_steward.subprocess, "run",
                    return_value=SimpleNamespace(returncode=0, stdout=json.dumps(inventory))), \
                 mock.patch.object(peer_steward, "_resolve_target",
                    return_value=("claude", "sid-notice", "notice")), \
                 mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
                peer_steward._resume_session_notice_obligations(duties, store)
            stored = pending.read(self.jobs.parent, "sid-notice", record["delivery_id"])
        self.assertEqual(len(duties), 1)
        self.assertEqual(len(sent), 1)
        body, target, producer, refs = sent[0]
        self.assertIn("compute run: finished", body)
        self.assertEqual(target, ("claude", "sid-notice"))
        self.assertEqual(producer["schema"], "session-notice-runtime-v1")
        self.assertEqual(producer["records"][0]["storage_sid"], "sid-notice")
        self.assertEqual(refs, [duties[0]["id"], record["delivery_id"]])
        self.assertEqual(stored["state"], "sent-ambiguous")

    def test_runner_preserves_notice_when_recipient_is_not_present(self):
        from types import SimpleNamespace
        import dispatch_pending_delivery as pending
        import session_notice

        env = {"HOME": str(self.root / "home"),
               "XDG_STATE_HOME": str(self.root / "xdg-state"),
               "AGENT_DISPATCH_JOBS": str(self.jobs)}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            record = _legacy_notice("claude", "sid-notice", key="run:malformed-pane",
                subject="compute run", text="finished", jobs=self.jobs)
            store = obligations.ObligationStore(self.jobs.parent)
            sessions = self.root / "xdg-state" / "hearting" / "session-tidy" / "sessions"
            sessions.mkdir(parents=True, exist_ok=True)
            (sessions / "known-seat.jsonl").write_text(
                json.dumps({"event": "start", "harness": "claude", "sid": "sid-notice"}) + "\n")
            self.jobs.write_text(
                "2026-10-24T00:00:00Z\topen\t/w\t/w\tslug\t"
                "attempt_id=att-known,parent_sid=sid-notice,parent_completion_delivery=claude-parent-runtime,"
                "dispatch_depth=1,worker_type=owner,route_id=rt-known,route_hash=sha256:known\n")
            peer_steward._discover_session_notice_duties(store)
            duties = store.list(kinds={"session-notice"})
            import peer_address
            import session_shell
            for presence in ("absent", "unknown"):
                with self.subTest(presence=presence):
                    with mock.patch.object(session_shell, "exact_binding",
                                           return_value=(None, "attachment-not-found")), \
                         mock.patch.object(peer_address, "presence", return_value=presence), \
                         mock.patch.object(peer_steward, "cmd_prompt") as send:
                        peer_steward._resume_session_notice_obligations(duties, store)
                    send.assert_not_called()
                    duty = store.get(duties[0]["id"])
                    self.assertEqual(duty["state"], "pending")
                    self.assertEqual(duty["observation"]["reason"], "recipient-unavailable")
                    self.assertEqual(duty["observation"]["recipient_sid"], "sid-notice")
                    stored = pending.read(self.jobs.parent, "sid-notice", record["delivery_id"])
                    self.assertEqual(stored["state"], "pending")

    def _census_notice_setup(self):
        import dispatch_pending_delivery as pending
        record = _legacy_notice("claude", "sid-notice", key="run:census",
            subject="compute run", text="finished", jobs=self.jobs)
        store = obligations.ObligationStore(self.jobs.parent)
        sessions = self.root / "xdg-state" / "hearting" / "session-tidy" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / "known-seat.jsonl").write_text(
            json.dumps({"event": "start", "harness": "claude", "sid": "sid-notice"}) + "\n")
        self.jobs.write_text(
            "2026-10-24T00:00:00Z\topen\t/w\t/w\tslug\t"
            "attempt_id=att-known,parent_sid=sid-notice,parent_completion_delivery=claude-parent-runtime,"
            "dispatch_depth=1,worker_type=owner,route_id=rt-known,route_hash=sha256:known\n")
        peer_steward._discover_session_notice_duties(store)
        duties = store.list(kinds={"session-notice"})
        return record, store, duties, pending

    def test_one_native_census_per_read_pass_never_settles_or_expires_a_notice(self):
        """The presence census is read once per pass: a stale table never loses a notice.

        A stale ``present`` (the session ended after the table was read) acts like
        today's race between ``presence`` and the send: the courier's own claim and
        ack rules decide, and nothing is completed or acknowledged here. A stale
        ``absent`` (a session that appeared after the read) only withholds delivery
        for this pass; the next pass reads a fresh table and delivers."""
        import peer_address
        import session_shell
        from peer_read_context import PeerReadContext
        env = {"HOME": str(self.root / "home"),
               "XDG_STATE_HOME": str(self.root / "xdg-state"),
               "AGENT_DISPATCH_JOBS": str(self.jobs)}
        alive = {"harness": "claude", "sid": "sid-notice", "pid": 1, "env": {}, "binding": None}
        table = []
        reads = []

        def census():
            reads.append(list(table))
            return list(table)

        with mock.patch.dict(os.environ, env), \
             mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            record, store, duties, pending = self._census_notice_setup()
            with mock.patch.object(session_shell, "exact_binding",
                                   return_value=(None, "attachment-not-found")), \
                 mock.patch.object(peer_address, "native_sessions", side_effect=census), \
                 mock.patch.object(peer_steward, "cmd_prompt", return_value=1) as send:
                # Stale absent: the session shows up right after this pass read the table.
                context = PeerReadContext(registry_append_only=True)
                peer_steward._resume_session_notice_obligations(duties, store, read_context=context)
                table.append(alive)
                peer_steward._resume_session_notice_obligations(
                    [store.get(duties[0]["id"])], store, read_context=context)
                self.assertEqual(len(reads), 1, "one census for the whole pass and its sweeps")
                send.assert_not_called()
                duty = store.get(duties[0]["id"])
                self.assertEqual(duty["state"], "pending")
                self.assertEqual(duty["observation"]["reason"], "recipient-unavailable")
                self.assertEqual(pending.read(self.jobs.parent, "sid-notice",
                                              record["delivery_id"])["state"], "pending")
                # Stale present: the table says live, the native process is already gone.
                context = PeerReadContext(registry_append_only=True)
                peer_steward._resume_session_notice_obligations(
                    [store.get(duties[0]["id"])], store, read_context=context)
                table.clear()
                peer_steward._resume_session_notice_obligations(
                    [store.get(duties[0]["id"])], store, read_context=context)
                self.assertEqual(len(reads), 2, "a new pass reads the table again")
                self.assertEqual(reads[1], [alive])
                duty = store.get(duties[0]["id"])
                self.assertNotEqual(duty["state"], "complete")
                self.assertNotEqual(pending.read(self.jobs.parent, "sid-notice",
                                                 record["delivery_id"])["state"], "acked")
                # The next pass (new context, the session gone) records the loss and keeps the duty.
                send.reset_mock()
                peer_steward._resume_session_notice_obligations(
                    [store.get(duties[0]["id"])], store)
                self.assertEqual(len(reads), 3)
                send.assert_not_called()
                duty = store.get(duties[0]["id"])
                self.assertEqual(duty["state"], "pending")
                self.assertEqual(duty["observation"]["reason"], "recipient-unavailable")
                self.assertEqual(pending.read(self.jobs.parent, "sid-notice",
                                              record["delivery_id"])["state"], "pending")

    def test_old_duties_yield_to_a_notice_accepted_mid_pass(self):
        """Each old non-notice duty is followed by the runner's new-notice check."""
        order = []
        checker = mock.Mock()
        checker.advance.side_effect = lambda duty, _store: order.append(duty["id"])
        store = mock.Mock()
        store.get.return_value = None
        duties = [{"id": f"steward-check-{index}", "state": "pending",
                   "intent": {"kind": "steward-check"}} for index in range(3)]
        with mock.patch.object(peer_steward, "_steward_check_module", return_value=checker):
            peer_steward._reconcile_obligations(
                store, duties, between_duties=lambda: order.append("notice-check"))
        self.assertEqual(order, ["steward-check-0", "notice-check", "steward-check-1",
                                 "notice-check", "steward-check-2", "notice-check"])

    def _runner_pass_with_notices(self, plant, *, woken=()):
        """One real runner pass over ten finished owners; what it did, in order.

        A notice is accepted by another process while each step named in ``plant`` runs.
        ``woken`` are duties another process adds, with a wake, once the pass rests.
        The proofs cost 0.6 s of a fake clock, so a slice of the settlement holds two and
        the pass's five seconds nine. Reading, sending and native steps are replaced."""
        from types import SimpleNamespace
        import dispatch_registry_cache
        import dispatch_supervision
        from dispatch_terminal_commit import CompletionState

        class PassEnded(Exception):
            pass

        recent = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(time.time() - 86400))
        self.jobs.write_text("".join(
            f"{recent}\tdone\t/repo\t/wt\towner\t" + ",".join((
                "attempt_schema_version=2", "dispatch_depth=1", "worker_type=owner",
                "launch_started=1", "supervisor_lease=flock-v1",
                "supervisor_lease_file=/fixture/owner.lease", "log_file=/fixture/owner.log",
                f"attempt_id=att-{number}", "workflow_completion=runtime-v1",
                "note=completed-supervisor")) + "\n" for number in range(10)), encoding="utf-8")
        dispatch_registry_cache.clear_cache()
        self.addCleanup(dispatch_registry_cache.clear_cache)
        evidence = self.root / "terminal-evidence.json"
        evidence.write_text("sealed", encoding="utf-8")
        now, events = [0.0], []

        def step(name, result=None):
            events.append(name)
            if name in plant:
                plant.remove(name)
                obligations.ObligationStore(self.root).create(
                    "notice-during-" + name, "run-notice", {"key": name}, {"ref": name})
            return result

        def prove(_jobs, _status, metadata):
            now[0] += 0.6
            return step(metadata["attempt_id"], CompletionState("complete"))

        def hand_over(duties, store, **_kwargs):
            for duty in duties:
                events.append(duty["id"])
                store.update(duty["id"], state="complete")

        def settlement_context(_store):
            context = batch_obligations.OwnerSettlementReadContext()
            context._dependency_watcher_fallback = True
            context._clock = lambda: now[0]
            context.limit_owner_scan(batch_obligations.RUNNER_OWNER_SCAN_BUDGET_S)
            return context

        store = obligations.ObligationStore(self.root)
        store.create("old-duty", "steward-check", {"key": "old"}, {})
        real_duties = peer_steward._runner_duties
        checker = mock.Mock()
        checker.advance.side_effect = lambda duty, _store, **_k: step(duty["id"])
        checker.reconcile_all.side_effect = lambda *_a: step("steward-roles")
        wakes = [woken] if woken else []

        def rest(fds, *_args):
            if not wakes:
                raise PassEnded
            for duty_id in wakes.pop():
                store.create(duty_id, "steward-check", {"key": duty_id}, {})
            return fds, [], []

        snapshot = {"watch_root": self.root, "watches": (), "jobs_stamps": {},
                    "batches": {"signature": ()}}
        with (store.root / obligations.RUNNER_LOCK_NAME).open("w") as lock, \
                contextlib.ExitStack() as stack:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for patch in (
                mock.patch.object(peer_steward, "_runner_readiness_loop"),
                mock.patch.object(peer_steward, "_runner_settlement_context",
                                  side_effect=settlement_context),
                mock.patch.object(peer_steward, "_steward_check_module", return_value=checker),
                mock.patch.object(peer_steward, "_steward_relation_pass",
                                  side_effect=contextlib.nullcontext),
                mock.patch.object(peer_steward, "_round_end_observation", return_value=None),
                mock.patch.object(peer_steward, "_discover_session_notice_duties",
                                  return_value=True),
                mock.patch.object(peer_steward, "_runner_duties", side_effect=lambda *a: (
                    step("selected"), real_duties(*a))[1]),
                mock.patch.object(peer_steward, "_publish_run_states"),
                mock.patch.object(peer_steward, "_resume_session_notice_obligations",
                                  side_effect=hand_over),
                mock.patch.object(peer_steward, "_external_obligation_snapshot",
                                  side_effect=lambda: step("external-snapshot", snapshot)),
                mock.patch.object(peer_steward, "_watch_reconciliation_needed",
                                  return_value=False),
                mock.patch.object(peer_steward, "_publish_watch_readiness",
                                  side_effect=lambda *a, **k: step("publish-watches")),
                mock.patch.object(peer_steward, "_runner_maintenance_pass",
                                  side_effect=lambda *_a: step("maintenance")),
                mock.patch.object(peer_steward, "_runner_readiness_fds", return_value=[]),
                mock.patch.object(peer_steward, "_pass_native_sessions", return_value=()),
                mock.patch.object(peer_steward, "_watch_root", return_value=self.root),
                # The runner opens its wake input only as the process it is started as.
                mock.patch.object(peer_steward, "__name__", "__main__"),
                mock.patch.object(peer_steward.select, "select", side_effect=rest),
                mock.patch.object(batch_obligations, "_jobs_paths", return_value=[self.jobs]),
                mock.patch.object(batch_obligations, "_owner_settlement_dependency_paths",
                                  return_value=(evidence,)),
                mock.patch.object(dispatch_supervision, "update_open_attempt_stall_observations",
                                  side_effect=lambda *_a: step("stall")),
                mock.patch("dispatch_terminal_commit.owner_completion_state", side_effect=prove),
                mock.patch("dispatch_completion_join.materialize_after_terminal_close"),
                split_patch("dispatch_contract.supervisor_lease_is_held", return_value=False),
            ):
                stack.enter_context(patch)
            with self.assertRaises(PassEnded):
                peer_steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.root, lock_fd=lock.fileno(), service_current=None))
        return events

    def test_a_notice_accepted_during_the_settlement_goes_before_its_next_slice(self):
        """An answer a person just gave waited for the whole five seconds of proofs."""
        events = self._runner_pass_with_notices({"att-2"})
        owners = [event for event in events if event.startswith("att-")]
        self.assertEqual(owners, [f"att-{number}" for number in range(9)],
                         "the pass proves what its budget admits, each owner once")
        self.assertEqual(events[events.index("att-2"):][:4],
                         ["att-2", "att-3", "notice-during-att-2", "att-4"])

    def test_a_notice_accepted_during_a_step_of_the_pass_goes_before_the_next_step(self):
        steps = ["steward-roles", "old-duty", "external-snapshot", "stall", "publish-watches",
                 "maintenance"]
        events = self._runner_pass_with_notices(set(steps))
        for name in steps:
            with self.subTest(step=name):
                self.assertEqual(events[events.index(name) + 1:][:1], ["notice-during-" + name])
                self.assertEqual(events.count("notice-during-" + name), 1)

    def test_a_notice_accepted_while_a_wake_is_answered_goes_before_its_next_duty(self):
        woken = ("woken-1", "woken-2")
        events = self._runner_pass_with_notices(set(woken), woken=woken)
        for name in woken:
            self.assertEqual(events[events.index(name) + 1:][:1], ["notice-during-" + name])

    def test_a_notice_accepted_while_a_pass_selects_its_duties_goes_in_that_pass(self):
        """It is in no list of the pass, and nothing after it need change the active index."""
        events = self._runner_pass_with_notices({"selected"})
        self.assertEqual(events[:4], ["steward-roles", "selected", "old-duty",
                                      "notice-during-selected"])

    def test_gone_recipient_terminal_backlog_does_not_starve_a_fresh_notice(self):
        """2026-11-11: terminal notices for gone sessions held a question answer forever.

        Terminal groups always went first and a gone recipient's group only
        recorded ``recipient-unavailable``, so a progress-class notice for a
        live session was never selected. A group found unavailable sent nothing,
        so the same pass goes on to the next live group; found-gone groups then
        take every other pass, and the fresh group is the first one sent.
        """
        from types import SimpleNamespace

        case_root = self.root / "notice-gone-backlog"
        case_root.mkdir()
        jobs = case_root / "jobs.log"
        jobs.touch()
        env = {"HOME": str(case_root / "home"), "XDG_STATE_HOME": str(case_root / "state"),
               "XDG_DATA_HOME": str(case_root / "data"), "XDG_CONFIG_HOME": str(case_root / "config"),
               "XDG_CACHE_HOME": str(case_root / "cache"),
               "HARNESS_STATE_ROOT": str(case_root / "harness"),
               "AGENT_PEER_LEDGER_ROOT": str(case_root / "peer-ledger"),
               "AGENT_DISPATCH_JOBS": str(jobs)}
        gone = ("sid-a-gone", "sid-b-gone", "sid-c-gone")
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            for sid in gone:
                self.assertIsNotNone(_legacy_notice(
                    "claude", sid, key="notice:gone:" + sid, subject="done", text="old",
                    jobs=jobs, required_action="report-to-user"))
            self.assertIsNotNone(_legacy_notice(
                "claude", "sid-z-live", key="notice:fresh", subject="answer", text="fresh",
                jobs=jobs))
            store = obligations.ObligationStore(case_root)
            inventory = {"result": {"agents": [{"agent": "claude",
                "agent_session": {"value": "sid-z-live"}, "pane_id": "pane-z-live"}]}}
            sent = []

            def courier(_args, *, expected_recipient, on_prepared, producer_binding=None):
                sent.append(expected_recipient)
                on_prepared("fresh-transfer")
                return 0

            selection = {}
            census = mock.Mock(return_value=SimpleNamespace(
                stdout=json.dumps(inventory), returncode=0))
            with mock.patch.object(peer_steward, "_herdr_argv", return_value=["herdr"]), \
                 mock.patch.object(peer_steward.subprocess, "run", census), \
                 mock.patch.object(peer_steward, "_resolve_target",
                                   return_value=("claude", "sid-z-live", "current")), \
                 mock.patch.object(peer_steward.peer_message, "_read_pending", return_value=None), \
                 mock.patch.object(peer_steward, "_schedule_message_obligation"), \
                 mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
                peer_steward._reconcile_obligations(
                    store, store.list(kinds={"session-notice"}), notice_selection=selection,
                    runner_incarnation="runner-gone-backlog")
                # One pass found the three never-tried gone recipients and still
                # reached the live group (one census for the pass, no send to them).
                self.assertEqual(sent, [("claude", "sid-z-live")])
                self.assertEqual(census.call_count, 1)
                self.assertEqual(selection["last_group"], ("claude", "sid-z-live"))
                for duty in store.list(kinds={"session-notice"}):
                    if duty["intent"]["identity"]["storage_sid"] in gone:
                        self.assertEqual(duty["observation"]["reason"], "recipient-unavailable")
                # The gone groups keep their every-other-pass turn and stay open.
                for _pass in range(2):
                    peer_steward._reconcile_obligations(
                        store, store.list(kinds={"session-notice"}), notice_selection=selection,
                        runner_incarnation="runner-gone-backlog")
            self.assertEqual(sent, [("claude", "sid-z-live")])
            self.assertIn(selection["last_parked_group"],
                          {("claude", sid) for sid in gone})
            for duty in store.list(kinds={"session-notice"}):
                if duty["intent"]["identity"]["storage_sid"] in gone:
                    self.assertEqual(duty["state"], "pending")

    # 12-11: a receipt-waiting or set-aside notice group took every pass, so a steward's panel
    # notice (progress class) after it was never picked. Scene of the cause unit's repro.
    STEWARD = "sid-steward-a"

    @contextlib.contextmanager
    def _blocked_scene(self, case, *, steward="claude", blocked=1, prompted=False, plain=0):
        """Live terminal groups whose handed-over transfers wait on a receipt, then the steward's notices."""
        import dispatch_pending_delivery as pending
        import peer_address
        import session_notice
        case_root = self.root / case
        case_root.mkdir()
        jobs = case_root / "jobs.log"
        jobs.touch()
        env = {"HOME": str(case_root / "home"), "XDG_STATE_HOME": str(case_root / "state"),
               "XDG_DATA_HOME": str(case_root / "data"), "XDG_CONFIG_HOME": str(case_root / "config"),
               "XDG_CACHE_HOME": str(case_root / "cache"),
               "HARNESS_STATE_ROOT": str(case_root / "harness"),
               "AGENT_PEER_LEDGER_ROOT": str(case_root / "peer-ledger"),
               "AGENT_DISPATCH_JOBS": str(jobs)}
        scene = {"sent": [], "records": [], "refs": {}, "jobs": jobs, "selection": {}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env))
            stack.enter_context(mock.patch.object(obligations, "ensure_normal_runner", return_value=True))
            store = scene["store"] = obligations.ObligationStore(case_root)
            for index in range(blocked):
                sid = "sid-t%02d-live" % index
                session_notice.notify("claude", sid, key="notice:report:" + sid, subject="done",
                                      text="finished", required_action="report-to-user", jobs=jobs)
                duty = next(duty for duty in store.list(kinds={"run-notice", "session-notice"})
                            if duty["intent"]["identity"]["recipient_session_id"] == sid)
                ref = "%032x" % (index + 1)
                store.update(duty["id"], observation={"transfer_ref": ref})
                scene["refs"][ref] = {"ref": ref, "state": "queued", "handed_over_at": time.time() - 60,
                                      "to": {"harness": "claude", "session_id": sid}}
            stamp = 1_765_400_000_000_000_000   # fixed: the notices' ids derive from it
            scene["n3"] = session_notice.notify(
                steward, self.STEWARD, key=session_notice.panel_key(steward, self.STEWARD, stamp, 0),
                subject="steward", text="took X; next: run steward check",
                required_action="run-steward-check", jobs=jobs)
            scene["n4"] = session_notice.notify(
                steward, self.STEWARD, key=session_notice.panel_key(steward, self.STEWARD, stamp + 10, 0),
                subject="steward", text="let go of X; you supervise none",
                required_action="read-notice", jobs=jobs)
            for index in range(plain):
                session_notice.notify(steward, self.STEWARD, key="notice:plain:%d" % index,
                                      subject="progress", text="step %d" % index, jobs=jobs)

            def courier(_args, *, expected_recipient, on_prepared, producer_binding=None, **_kw):
                scene["sent"].append(expected_recipient)
                scene["records"].append([row["delivery_id"] for row in producer_binding["records"]])
                on_prepared("%032x" % (0xa000 + len(scene["sent"])))
                return 0

            for patch in (
                    mock.patch.object(peer_address, "presence", return_value="present"),
                    mock.patch.object(peer_steward, "_current_shell_binding",
                                      return_value=(None, "attachment-unavailable")),
                    mock.patch.object(peer_steward.peer_message, "_read_pending",
                                      side_effect=lambda ref, **_kw: dict(scene["refs"][ref])
                                      if ref in scene["refs"] else None),
                    mock.patch.object(peer_steward, "_prompted_since", return_value=prompted),
                    mock.patch.object(peer_steward, "_codex_turn_in_progress", return_value=False),
                    mock.patch.object(peer_steward, "_schedule_message_obligation"),
                    mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier)):
                stack.enter_context(patch)

            def top_pass():
                # The runner's top-of-loop pass: every active notice duty at once.
                before = len(scene["sent"])
                peer_steward._reconcile_obligations(
                    store, store.list(kinds={"run-notice", "session-notice"}, fast_active_only=True),
                    notice_selection=scene["selection"], runner_incarnation="runner-" + case)
                return scene["sent"][before:]

            scene["pass"] = top_pass
            scene["record"] = lambda notice: pending.read(case_root, self.STEWARD, notice["delivery_id"])
            yield scene

    def test_a_notice_behind_a_group_waiting_on_its_receipt_goes_on_the_first_pass(self):
        """A live group that sends nothing (its transfer waits on a receipt) does not end the pass.

        Every harness meets the same order: a Claude or Codex steward gets its panel notice on
        the runner's first full pass; an OpenCode steward's notice is its own native carrier's,
        so the runner never holds it either. The waiting group is never sent again."""
        for steward in ("claude", "codex", "opencode"):
            with self.subTest(steward=steward), self._blocked_scene("first-" + steward, steward=steward) as scene:
                first = scene["pass"]()
                later = scene["pass"]() + scene["pass"]()
                store = scene["store"]
                waiting = [duty for duty in store.list(kinds={"run-notice", "session-notice"})
                           if duty["intent"]["identity"]["recipient_session_id"] == "sid-t00-live"]
                self.assertEqual([duty["state"] for duty in waiting], ["pending"])
                self.assertEqual(waiting[0]["observation"]["transfer_ref"], "%032x" % 1)
                if steward == "opencode":
                    self.assertEqual(first + later, [])
                    reasons = {(duty.get("observation") or {}).get("reason")
                               for duty in store.list(kinds={"run-notice"})
                               if duty["intent"]["identity"]["recipient_session_id"] == self.STEWARD}
                    self.assertEqual(reasons, {"native-opencode-carrier-owns-notice"})
                    continue
                self.assertEqual(first, [(steward, self.STEWARD)])
                self.assertEqual(later, [], "nothing is sent twice, and the waiting group is not resent")
                n3, n4 = scene["record"](scene["n3"]), scene["record"](scene["n4"])
                self.assertEqual((n3["state"], n3.get("expiry_reason")), ("rejected", "notice-obligation-resolved"))
                self.assertEqual(n4["state"], "sent-ambiguous")

    def test_a_set_aside_transfer_ends_its_duty_and_is_not_sent_again(self):
        """#2297's set-aside transfer is neither resent nor lost, and its duty ends.

        Once the session took a prompt after the hand-over, the waiting duty completes as
        ``handed-over`` (its reason and moment kept, its notice record untouched); it is no
        candidate on any later pass and the steward's notice goes on the first one."""
        with self._blocked_scene("set-aside", prompted=True) as scene:
            store = scene["store"]
            waiting = next(duty for duty in store.list(kinds={"run-notice", "session-notice"})
                           if duty["intent"]["identity"]["recipient_session_id"] == "sid-t00-live")
            import dispatch_pending_delivery as pending
            record_before = pending.read(scene["jobs"].parent, "sid-t00-live", waiting["intent"]["delivery_id"])
            sent = [scene["pass"]() for _pass in range(3)]
            self.assertEqual(sent, [[("claude", self.STEWARD)], [], []])
            ended = store.get(waiting["id"])
            self.assertEqual((ended["state"], ended["delivery"]), ("complete", "handed-over"))
            self.assertEqual(ended["observation"]["reason"], "transfer-awaiting-receipt")
            self.assertEqual(ended["observation"]["transfer_ref"], "%032x" % 1)
            self.assertIn("transfer_handed_over_at", ended["observation"])
            self.assertNotIn(waiting["id"], {duty["id"] for duty in store.list(
                kinds={"run-notice", "session-notice"}, fast_active_only=True)})
            self.assertEqual(pending.read(scene["jobs"].parent, "sid-t00-live",
                                          waiting["intent"]["delivery_id"]), record_before)

    def test_many_blocked_terminal_groups_never_starve_a_progress_notice(self):
        """More blocked terminal groups than one pass tries still never hold the steward's notice.

        A group that sent nothing gives up its priority until its notices change, so the next
        pass reaches the groups that may send; the blocked ones keep their turn and stay open."""
        blocked = 11   # more than one pass tries (NOTICE_SWEEP_LIMIT, checked below)
        with self._blocked_scene("many-blocked", blocked=blocked) as scene:
            sent = [scene["pass"]() for _pass in range(4)]
            self.assertEqual([batch for batch in sent if batch], [[("claude", self.STEWARD)]])
            self.assertTrue(sent[0] == [] and sent[1] == [("claude", self.STEWARD)], sent)
            held = scene["selection"]["held_groups"]
            self.assertTrue({("claude", "sid-t%02d-live" % index) for index in range(blocked)} <= set(held))
            states = {duty["state"] for duty in scene["store"].list(kinds={"run-notice", "session-notice"})
                      if duty["intent"]["identity"]["recipient_session_id"] != self.STEWARD}
            self.assertEqual(states, {"pending"})
        self.assertGreater(blocked, peer_steward.NOTICE_SWEEP_LIMIT)

    def test_a_blocked_group_ahead_keeps_the_order_inside_the_next_group(self):
        """Going past a blocked group sends the next group's notices in the same order as without it."""
        orders = {}
        for blocked in (0, 1):
            with self._blocked_scene("order-%d" % blocked, blocked=blocked, plain=3) as scene:
                self.assertEqual(scene["pass"](), [("claude", self.STEWARD)])
                orders[blocked] = scene["records"]
        self.assertEqual(len(orders[0][0]), 4)   # three plain notices and the current panel notice
        self.assertEqual(orders[1], orders[0])

    def test_absent_answer_recipient_does_not_starve_live_notice_and_only_settles_past_grace(self):
        """The absent group yields to the live group during and after the delivery window."""
        import peer_address
        import peer_steward_native
        import session_notice
        import dispatch_seat_handover as handover
        import human_wait_state as waits

        cases = ((29, "ended", "self", "pending", "recipient-unavailable"),
                 (31, "ended", "self", "complete", "recipient-session-ended-answer-preserved"),
                 (31, "unknown", "self", "pending", "recipient-unavailable"),
                 (31, "ended", "successor", "pending", "recipient-unavailable"),
                 (31, "ended", "unresolved", "pending", "recipient-lineage-unavailable"))
        for age, lifetime, disposition, state, reason in cases:
            with self.subTest(age=age, lifetime=lifetime, disposition=disposition):
                case_root = self.root / f"answer-gone-{age}-{lifetime}-{disposition}"
                case_root.mkdir()
                jobs = case_root / "jobs.log"
                jobs.touch()
                env = {"HOME": str(case_root / "home"),
                       "XDG_STATE_HOME": str(case_root / "state"),
                       "XDG_DATA_HOME": str(case_root / "data"),
                       "XDG_CONFIG_HOME": str(case_root / "config"),
                       "XDG_CACHE_HOME": str(case_root / "cache"),
                       "HARNESS_STATE_ROOT": str(case_root / "harness"),
                       "AGENT_PEER_LEDGER_ROOT": str(case_root / "peer-ledger"),
                       "AGENT_DISPATCH_JOBS": str(jobs)}
                binding = {"request_id": "req-gone", "harness": "claude",
                           "session_id": "sid-a-gone"}
                with mock.patch.dict(os.environ, env), \
                     mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
                     mock.patch.object(waits, "message_binding_valid", return_value=True), \
                     mock.patch.object(waits, "message_answer_body", return_value="answer"):
                    import hashlib
                    import dispatch_pending_delivery as pending
                    from harness_capabilities import parent_completion
                    def retain(sid, receipt):
                        delivery_id = "delivery-" + hashlib.sha256(
                            receipt["key"].encode()).hexdigest()
                        record = pending.create(
                            case_root, recipient_kind=parent_completion("claude")["carrier"],
                            recipient_key=sid, delivery_id=delivery_id,
                            session_generation="", session_generation_supported="0",
                            attempt_ids=[], parent_attempt_id="", route_id="route-free",
                            route_node="notice", receipt=receipt,
                            receipt_digest=session_notice.receipt_digest(receipt),
                            row_revisions={},
                            lineage=[session_notice._stored_lineage(jobs, {
                                "kind": "provenance", "harness": "claude",
                                "session_id": sid})])
                        self.assertTrue(obligations.retain_session_notice(
                            jobs, "claude", sid, record))

                    seats = case_root / "state" / "hearting" / "session-tidy" / "sessions"
                    seats.mkdir(parents=True, exist_ok=True)
                    (seats / "known-seat.jsonl").write_text(
                        json.dumps({"event": "start", "harness": "claude",
                                    "sid": "sid-z-live"}) + "\n")
                    retain("sid-a-gone", session_notice.validate({
                        "schema_version": 1, "kind": "notice", "key": "question-answer:req-gone",
                        "subject": "Question answer", "text": "private-answer",
                        "required_action": "read-question-answer", "answer_binding": binding}))
                    retain("sid-z-live", session_notice.validate({
                        "schema_version": 1, "kind": "notice", "key": "notice:fresh",
                        "subject": "note", "text": "fresh", "required_action": "read-notice"}))
                    store = obligations.ObligationStore(case_root)
                    sent = []

                    def courier(_args, *, expected_recipient, on_prepared,
                                producer_binding=None):
                        sent.append(expected_recipient)
                        on_prepared("fresh-transfer")
                        return 0

                    selection = {}
                    answer_id = next(
                        d["id"] for d in store.list(kinds={"run-notice"})
                        if d["intent"]["identity"]["storage_recipient"] == "sid-a-gone")
                    answer = store.get(answer_id)
                    answer["accepted_at"] -= age * 86400
                    store._write_record(store._record_path(answer_id), answer)
                    with mock.patch.object(
                            peer_address, "presence",
                            side_effect=lambda _h, sid, **_k: (
                                "present" if sid == "sid-z-live" else "absent")), \
                         mock.patch.object(peer_steward_native, "native_lifetime",
                                           return_value=lifetime), \
                         mock.patch.object(
                             handover, "seat_way",
                             side_effect=lambda sid, harness, **_k: (
                                 ((harness, sid),) if sid == "sid-z-live" else
                                 {"self": ((harness, sid),), "unresolved": None,
                                  "successor": ((harness, sid), (harness, "sid-next"))}[disposition])), \
                         mock.patch.object(peer_steward, "_resolve_target",
                                           return_value=("claude", "sid-z-live", "current")), \
                         mock.patch.object(peer_steward.peer_message, "_read_pending",
                                           return_value=None), \
                         mock.patch.object(peer_steward, "_schedule_message_obligation"), \
                         mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
                        peer_steward._reconcile_obligations(
                            store, store.list(kinds={"session-notice", "run-notice"}),
                            notice_selection=selection, runner_incarnation="runner-answer")
                    answer = store.get(answer_id)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["state"], state)
                    self.assertEqual(answer["observation"]["reason"], reason)
                    if state == "complete":
                        self.assertEqual(answer["observation"]["answer_binding"], binding)
                        self.assertEqual(answer["delivery"], "not-required")
                        self.assertNotIn(answer_id, {duty["id"] for duty in store.list()})
                    # The group behind the gone one is reached in the same pass.
                    self.assertEqual(sent, [("claude", "sid-z-live")])

    def test_notice_runner_rotates_past_blocked_recipient_groups(self):
        from types import SimpleNamespace
        import dispatch_pending_delivery as pending
        import session_notice

        cases = ("pane-unavailable", "queued", "unverified", "pending")
        for case in cases:
            with self.subTest(blocker=case):
                case_root = self.root / ("notice-fairness-" + case)
                case_root.mkdir()
                jobs = case_root / "jobs.log"
                jobs.touch()
                env = {
                    "HOME": str(case_root / "home"),
                    "XDG_STATE_HOME": str(case_root / "state"),
                    "XDG_DATA_HOME": str(case_root / "data"),
                    "XDG_CONFIG_HOME": str(case_root / "config"),
                    "XDG_CACHE_HOME": str(case_root / "cache"),
                    "HARNESS_STATE_ROOT": str(case_root / "harness"),
                    "AGENT_PEER_LEDGER_ROOT": str(case_root / "peer-ledger"),
                    "AGENT_DISPATCH_JOBS": str(jobs),
                }
                with mock.patch.dict(os.environ, env), \
                     mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
                    front_record = _legacy_notice(
                        "claude", "sid-a-blocked", key="notice:" + case + ":front",
                        subject="front", text="blocked", jobs=jobs)
                    back_record = _legacy_notice(
                        "claude", "sid-z-live", key="notice:" + case + ":back",
                        subject="back", text="deliver", jobs=jobs)
                    self.assertIsNotNone(front_record)
                    self.assertIsNotNone(back_record)
                    store = obligations.ObligationStore(case_root)
                    duties = store.list(kinds={"session-notice"})
                    by_sid = {duty["intent"]["identity"]["storage_sid"]: duty
                              for duty in duties}
                    front_duty = by_sid["sid-a-blocked"]
                    back_duty = by_sid["sid-z-live"]
                    transfer_ref = "front-transfer-" + case
                    transfer_state = {"queued": "queued", "unverified": "unverified",
                                      "pending": "pending"}.get(case)
                    if transfer_state:
                        store.update(front_duty["id"], observation={
                            "transfer_ref": transfer_ref,
                            "storage_sid": "sid-a-blocked",
                            "delivery_id": front_record["delivery_id"],
                            "recipient_sid": "sid-a-blocked",
                        })

                    from dispatch_recipient_receipt import receipt_marker
                    peer = peer_steward.peer_message
                    owner = "retained-rewake:" + front_duty["id"]
                    front_claim = pending.claim(case_root, "sid-a-blocked", front_record["delivery_id"],
                        claim_owner=owner, lease_seconds=30, jobs=jobs)
                    recipient = {"harness": "claude", "session_id": "sid-a-blocked"}
                    producer = {"schema": "session-notice-runtime-v1", "duty_id": front_duty["id"],
                        "jobs": str(jobs), "recipient": recipient, "records": [{
                            "duty_id": front_duty["id"], "storage_sid": "sid-a-blocked",
                            "delivery_id": front_record["delivery_id"],
                            "receipt_digest": front_record["receipt_digest"]}]}
                    _wire, actual_ref = peer.prepare_peer_message(receipt_marker(front_claim, "sid-a-blocked"),
                        {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}, recipient,
                        defer=True, refs=[front_duty["id"], front_record["delivery_id"]], producer_binding=producer)
                    pending.release_claim(case_root, "sid-a-blocked", front_record["delivery_id"], claim_owner=owner)
                    front_transfer = dict(peer._read_pending(actual_ref), state=transfer_state)
                    if transfer_state:
                        transfer_ref = actual_ref
                        store.update(front_duty["id"], observation={
                            "transfer_ref": transfer_ref, "storage_sid": "sid-a-blocked",
                            "delivery_id": front_record["delivery_id"], "recipient_sid": "sid-a-blocked"})
                    transfer_reads = []

                    def read_transfer(ref, **_kwargs):
                        if ref == transfer_ref:
                            transfer_reads.append(ref)
                            return dict(front_transfer)
                        return None

                    agents = [{"agent": "claude", "agent_session": {"value": "sid-z-live"},
                               "pane_id": "pane-z-live"}]
                    if case != "pane-unavailable":
                        agents.insert(0, {"agent": "claude",
                                          "agent_session": {"value": "sid-a-blocked"},
                                          "pane_id": "pane-a-blocked"})
                    inventory = {"result": {"agents": agents}}

                    sent = []

                    def courier(_args, *, expected_recipient, on_prepared,
                                producer_binding=None):
                        sent.append((expected_recipient, producer_binding))
                        on_prepared("back-transfer-" + case)
                        return 0

                    selection = {"state_root": str(case_root / "stale-root"),
                                 "runner_incarnation": "old-runner",
                                 "last_group": ("claude", "sid-z-live")}
                    with mock.patch.object(peer_steward, "_herdr_argv", return_value=["herdr"]), \
                         mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                             stdout=json.dumps(inventory), returncode=0)), \
                         mock.patch.object(peer_steward.peer_message, "_read_pending",
                                           side_effect=read_transfer), \
                         mock.patch.object(peer_steward, "_schedule_message_obligation") as schedule, \
                         mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
                        for _pass in range(3):
                            current = store.list(kinds={"session-notice"})
                            peer_steward._reconcile_obligations(
                                store, current, notice_selection=selection,
                                runner_incarnation="runner-" + case)

                    self.assertEqual([item[0] for item in sent],
                                     [("claude", "sid-z-live")])
                    self.assertEqual(sent[0][1]["recipient"],
                                     {"harness": "claude", "session_id": "sid-z-live"})
                    self.assertEqual(selection["state_root"], str(case_root.resolve()))
                    self.assertEqual(selection["runner_incarnation"], "runner-" + case)
                    # A group that sent nothing does not end the pass: z goes on the
                    # first pass; a found-away recipient is parked, so the third pass
                    # (a parked turn, then the live groups) ends at z.
                    swept = case in {"pane-unavailable", "invalid-pane"}
                    self.assertEqual(selection["last_group"],
                                     ("claude", "sid-z-live") if swept
                                     else ("claude", "sid-a-blocked"))
                    self.assertEqual(store.get(front_duty["id"])["state"], "pending")
                    self.assertEqual(store.get(back_duty["id"])["observation"]["transfer_ref"],
                                     "back-transfer-" + case)
                    original = pending.read(case_root, "sid-a-blocked",
                                            front_record["delivery_id"])
                    self.assertEqual(original["state"], "pending")
                    self.assertEqual(original["receipt_digest"], front_record["receipt_digest"])
                    self.assertIsNone(pending.read(case_root, "sid-z-live",
                                                   front_record["delivery_id"]))
                    front_observation = store.get(front_duty["id"])["observation"] or {}
                    self.assertEqual(front_observation.get("transfer_ref"),
                                     transfer_ref if transfer_state else None)
                    if case in {"queued", "unverified", "pending"}:
                        # Read once on each pass and never sent (12-11: tried, not skipped).
                        self.assertEqual(transfer_reads, [transfer_ref] * 3)
                    if case == "pending":
                        self.assertEqual(schedule.call_count, 3)
                    else:
                        schedule.assert_not_called()

    def test_registered_completion_retains_exact_native_turn_before_ack(self):
        from types import SimpleNamespace
        import dispatch_completion_join as join
        import dispatch_pending_delivery as pending
        attempt, sid, carrier = "att-native-retained", "native-thread", "codex-native-queue"
        receipt = {"schema_version": 2, "state": "ready", "parent_attempt_id": "parent-session-native",
            "job_registry": str(self.jobs), "children": [{"attempt_id": attempt, "status": "done",
                "readiness": "ready", "reason": "registry-closed", "required_action": "advance-completed",
                "harness": "codex"}]}
        revision, delivery_id = "revision-native", "delivery-native-retained"
        metadata = {"attempt_id": attempt, "attempt_schema_version": "2", "dispatch_depth": "1",
            "worker_type": "stage", "parent_sid": sid, "parent_completion_delivery": carrier,
            "delivery_intent": "1", "delivery_id": delivery_id,
            "delivery_receipt_digest": pending._canonical_receipt_digest(receipt),
            "delivery_row_revision": revision, "route_id": "rt-native", "route_node": "execute",
            "parent_attempt_id": "-", "harness": "codex"}
        row = SimpleNamespace(status="done", metadata=metadata)
        pending.create(self.root, recipient_kind=carrier, recipient_key=sid, delivery_id=delivery_id,
            session_generation="", session_generation_supported="0", attempt_ids=[attempt],
            parent_attempt_id="-", route_id="rt-native", route_node="execute", receipt=receipt,
            receipt_digest=pending._canonical_receipt_digest(receipt), row_revisions={attempt: revision})
        record = {**pending.read(self.root, sid, delivery_id), "_storage_key": sid}
        turn = {"thread_id": sid, "turn_id": "turn-native", "status": "inProgress"}
        with mock.patch.object(join, "current_attempt_row", return_value=row), \
             mock.patch.object(join, "pending_record_identity",
                               return_value=("rt-native", "execute", "-")), \
             mock.patch("dispatch_seat_handover.effective_parent", return_value=sid), \
             mock.patch("harness_capabilities.parent_completion", return_value={"carrier": carrier}), \
             mock.patch.object(obligations, "ensure_normal_runner"):
            self.assertTrue(obligations.retain_registered_completion(
                self.jobs, attempt, sid, carrier, delivery_record=record, receiving_turn=turn,
                request_context="Exact original request\nOUTPUT_FORMAT_CANARY: exact JSON"))
        duties = obligations.ObligationStore(self.jobs.parent).list(kinds={"registered-batch"})
        self.assertEqual(len(duties), 1)
        retained = duties[0]["observation"]["native_receiving_turn"]
        self.assertEqual((retained["thread_id"], retained["turn_id"], retained["delivery_id"]),
                         (sid, "turn-native", delivery_id))
        context = duties[0]["observation"]["native_request_context"]
        self.assertEqual(context["source"], "codex-userprompt-submit")
        self.assertEqual(context["status"], "available")
        self.assertEqual(context["text"], "Exact original request\nOUTPUT_FORMAT_CANARY: exact JSON")
        self.assertEqual((context["thread_id"], context["turn_id"], context["delivery_id"],
                          context["receipt_digest"], context["row_revision"]),
                         (sid, "turn-native", delivery_id,
                          metadata["delivery_receipt_digest"], revision))
        self.assertEqual(pending.read(self.root, sid, delivery_id)["state"], "pending")
        invalid_turn = {"thread_id": sid, "message_id": "not-a-turn", "status": "inProgress"}
        self.assertFalse(obligations.retain_registered_completion(
            self.jobs, attempt, sid, carrier, delivery_record=record, receiving_turn=invalid_turn))

    def test_native_continuation_preparation_keeps_first_body_for_same_id(self):
        duty = self.store.create("registered-batch-prepared-test", "registered-batch",
                                 {"jobs": str(self.jobs), "attempt_id": "att-prepared",
                                  "session_id": "sid-prepared", "harness": "codex",
                                  "server": "default"}, {"carrier": "codex-native-queue"})
        first = "receipt\nOriginal request and exact output format"
        _record, prepared = self.store.prepare_native_continuation(
            duty["id"], continuation_id="delivery-prepared", source_turn_id="turn-prepared",
            source={"source": "codex-userprompt-submit", "status": "available"},
            message=first)
        record = self.store.update(duty["id"], observation={"reason": "after-send"})
        self.assertEqual(record["observation"]["continuation_prepared"]["message"], first)
        _record, retried = self.store.prepare_native_continuation(
            duty["id"], continuation_id="delivery-prepared", source_turn_id="later-turn",
            source={"source": "unavailable", "status": "unavailable"},
            message="changed retry body")
        self.assertEqual(retried, prepared)
        self.assertEqual(self.store.get(duty["id"])["observation"]["continuation_source"]["source"],
                         "codex-userprompt-submit")

    def test_oversized_hook_prompt_is_unavailable_without_oversizing_the_duty(self):
        duty = self.store.create("registered-batch-large-prompt", "registered-batch",
                                 {"jobs": str(self.jobs), "attempt_id": "att-large-prompt",
                                  "session_id": "sid-large-prompt", "harness": "codex",
                                  "server": "default"}, {"carrier": "codex-native-queue"})
        binding = {"thread_id": "sid-large-prompt", "turn_id": "turn-large-prompt",
                   "delivery_id": "delivery-large-prompt", "receipt_digest": "digest-large",
                   "row_revision": "revision-large", "status": "inProgress"}
        retained = self.store.retain_native_receiving_turn(
            duty["id"], binding, request_context="x" * 140_000)
        self.assertEqual(retained["observation"]["native_request_context"]["status"],
                         "unavailable")
        self.assertEqual(retained["observation"]["native_request_context"]["reason"],
                         "hook-prompt-exceeds-obligation-record-limit")
        reloaded = self.store.get(duty["id"])
        self.assertEqual(reloaded["observation"]["native_receiving_turn"], binding)
        self.assertLessEqual(self.store._record_path(duty["id"]).stat().st_size,
                             obligations._MAX_RECORD_BYTES)

    def _parent_handover(self, harness="codex"):
        import dispatch_supervision as supervision
        import dispatch_pending_delivery as pending
        from harness_capabilities import parent_completion
        carrier = parent_completion(harness)["carrier"]
        attempt_id = "att-stopped-owner-" + harness
        metadata = {"attempt_schema_version": "2", "attempt_id": attempt_id,
            "dispatch_depth": "1", "worker_type": "owner", "parent_sid": "idle-parent",
            "harness": harness, "parent_harness": harness, "parent_completion_delivery": carrier,
            "note": "dead-worker-blocked", "delivery_intent": "1",
            "delivery_id": "delivery-original-" + harness}
        self.jobs.write_text("2026-10-18T01:00:00Z\tdone\t/r\t/w\towner\t" +
                             ",".join(f"{k}={v}" for k,v in metadata.items()) + "\n")
        identity = {"jobs": str(self.jobs), "attempt_id": attempt_id,
                    "session_id": "idle-parent", "harness": harness, "server": "default"}
        old = self.store.create(obligations.stable_duty_id("registered-batch", identity),
                                 "registered-batch", identity, {"carrier": carrier})
        self.store.update(old["id"], state="complete", delivery="acked", cleanup="complete")
        answers = [{"id": "input-retained", "digest": "kept", "text": "continue approved scope"}]
        with mock.patch("dispatch_owner_input.retained", return_value=answers), \
             mock.patch("dispatch_owner_input.blocked_owner_answers", return_value=answers), \
             mock.patch("dispatch_replacement._replacement_in_flight", return_value=False), \
             mock.patch.object(obligations, "ensure_normal_runner") as ensure:
            result = supervision.handover_identity_refusal(self.jobs, attempt_id,
                {"reason": "replacement-parent-identity-unproven"})
            self.assertTrue(result["parent_notified"])
            records = list(pending.record_directory(self.root, "idle-parent").glob("*.json"))
            parsed_records = [json.loads(path.read_text()) for path in records]
            matching = [value for value in parsed_records if value.get("recipient_kind") == carrier]
            self.assertTrue(matching, f"harness={harness} records={[(r.get('recipient_kind'), r.get('delivery_id')) for r in parsed_records]}")
            record = matching[0]
            self.assertTrue(obligations.retain_registered_notice(self.jobs, record))
        self.assertEqual(ensure.call_count, 2)  # repeat producer requests the same runner/duty
        duties = self.store.list(states={"pending"}, kinds={"registered-batch"})
        self.assertEqual(len(duties), 1)
        self.assertEqual(self.store.get(old["id"])["state"], "complete")
        return duties[0], record, answers

    def test_idle_parent_handover_uses_existing_runner_without_a_hook_turn(self):
        import dispatch_pending_delivery as pending
        import dispatch_supervision as supervision
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness):
                duty, record, answers = self._parent_handover(harness)
                sent = []
                armed = []
                def courier(args, expected_recipient, on_prepared, producer_binding=None):
                    sent.append((expected_recipient, Path(args.body_file).read_text(), producer_binding))
                    on_prepared("a" * 32)
                    return 0
                census = {"result": {"agents": [{"agent": harness, "pane_id": "w1:p5",
                             "agent_session": {"value": "idle-parent"}}]}}
                with mock.patch("dispatch_owner_input.blocked_owner_answers", return_value=answers), \
                     mock.patch("dispatch_replacement._replacement_in_flight", return_value=False), \
                     mock.patch.object(peer_steward.subprocess, "run",
                         return_value=type("Result", (), {"stdout": json.dumps(census)})()), \
                     mock.patch.object(peer_steward, "_resolve_target", return_value=(harness, "idle-parent")), \
                     mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier), \
                     mock.patch.object(peer_steward.peer_message, "bind_dispatch_notice"), \
                     mock.patch.object(peer_steward.peer_message, "_read_pending", return_value={"state": "queued"}), \
                     mock.patch.object(supervision, "continue_for_parent", side_effect=lambda *a, **k:
                         armed.append(k) or {"state": "armed"}):
                    peer_steward._reconcile_obligations(self.store, [duty])
                    latest = self.store.get(duty["id"])
                    self.assertEqual((latest.get("observation") or {}).get("transfer_ref"), "a" * 32,
                        f"carrier={duty['intent']['carrier']} sends={len(sent)}")
                    peer_steward._reconcile_obligations(self.store, [latest])
                    self.assertEqual(len(sent), 1)
                    self.assertEqual(sent[0][0], (harness, "idle-parent"))
                    self.assertIn("scheduled the route's start under the parent's identity", sent[0][1])
                    self.assertEqual(sent[0][2]["schema"], "registered-runtime-completion-v1")
                    self.assertEqual(sent[0][2]["attempt_id"], duty["intent"]["identity"]["attempt_id"])
                    self.assertEqual(armed[0]["session_id"], "idle-parent")
                    exact = pending.read(self.root, "idle-parent", record["delivery_id"])
                    self.assertEqual(exact["state"], "sent-ambiguous")
                    # Sending is not ACK. Only the exact recipient receipt settles this notice.
                    pending.ack_received(self.root, "idle-parent", record["delivery_id"],
                        expected_identity=pending.received_ack_identity(exact, "idle-parent", record["delivery_id"]),
                        acked_by="fixture-exact-recipient")
                    peer_steward._reconcile_obligations(self.store, [self.store.get(duty["id"])])
                    self.assertEqual(self.store.get(duty["id"])["state"], "complete")
                    self.assertEqual(len(sent), 1)
                # Each adapter's fixture is distinct; no completed duty is reopened.
                for path in pending.record_directory(self.root, "idle-parent").glob("*.json"):
                    path.unlink()

    def test_obsolete_handover_retires_without_waking_a_parent(self):
        duty, record, answers = self._parent_handover()
        with mock.patch("dispatch_owner_input.blocked_owner_answers", return_value=[]), \
             mock.patch.object(peer_steward, "cmd_prompt") as send:
            peer_steward._reconcile_obligations(self.store, [duty])
        send.assert_not_called()
        self.assertEqual(self.store.get(duty["id"])["state"], "complete")

    def test_new_handover_preserves_a_live_claim_and_recipient_identity(self):
        import dispatch_pending_delivery as pending
        duty, record, answers = self._parent_handover()
        # The parent is addressed by its exact session (codex:idle-parent); a live
        # claim held by another carrier is never taken over or resent.
        with mock.patch("dispatch_owner_input.blocked_owner_answers", return_value=answers), \
             mock.patch("dispatch_replacement._replacement_in_flight", return_value=False), \
             mock.patch.object(peer_steward.subprocess, "run", return_value=type("Result", (), {
                 "stdout": json.dumps({"result": {"agents": [{"agent": "codex", "pane_id": "w1:p5",
                     "agent_session": {"value": "idle-parent"}}]}})})()), \
             mock.patch.object(peer_steward, "cmd_prompt") as send:
            self.assertEqual(pending.read(self.root, "idle-parent", record["delivery_id"])["attempts"], 0)
            pending.claim(self.root, "idle-parent", record["delivery_id"], claim_owner="other-live-carrier",
                          lease_seconds=300, require_generation_proof=False, jobs=self.jobs)
            peer_steward._reconcile_obligations(self.store, [duty])
        send.assert_not_called()
        self.assertIn(self.store.get(duty["id"])["state"], {"pending", "unknown"})
        self.assertEqual(pending.read(self.root, "idle-parent", record["delivery_id"])["claim_owner"],
                         "other-live-carrier")

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_unsupported_observer_releases_same_lock_without_losing_accepted_duties(self):
        self._check_observer_handoff(supported=False)

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_supported_observer_keeps_its_pid_and_same_lock(self):
        self._check_observer_handoff(supported=True)

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_claude_only_observer_is_replaced_for_shared_activation_delivery(self):
        self._check_observer_handoff(supported=False, native_only=True)

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_a_legacy_observer_keeps_its_pid_while_current_runner_starts(self):
        self._check_observer_handoff(supported=False, legacy=True)

    def _check_observer_handoff(self, supported, legacy=False, native_only=False):
        duty = self.store.create("registered-batch-fixture", "registered-batch",
                                 {"session_id": "parent"}, {"carrier": "claude-parent-runtime"})
        prior = self.store.create("message-fixture", "message", {"session_id": "other"}, {"ref": "old"})
        script = self.root / "peer-steward.py"
        source = "import time\nprint('ready', flush=True)\ntime.sleep(30)\n"
        if supported:
            source = ("def _resume_registered_obligation():\n"
                      "    from dispatch_session_sweep import addressed_records\n" + source)
        elif native_only:
            source = "def _resume_registered_obligation(): pass\n" + source
        script.write_text(source)
        lock_path = self.store.root / ("runner.lock" if legacy else obligations.RUNNER_LOCK_NAME)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        process = subprocess.Popen([sys.executable, str(script), "__obligation-runner",
                                    "--state-root", str(self.root), "--lock-fd", str(fd)],
                                   pass_fds=(fd,), stdout=subprocess.PIPE, text=True)
        os.close(fd)
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            with mock.patch.object(obligations.subprocess, "Popen") as spawned, \
                    mock.patch.object(obligations, "_RUNNERS", []):
                self.assertTrue(obligations.ensure_runner(self.root))
                if legacy:
                    self.assertIsNone(process.poll())
                    spawned.assert_called_once()
                    self.assertEqual(len(spawned.call_args.kwargs["pass_fds"]), 1)
                    self.assertNotEqual(lock_path.name, obligations.RUNNER_LOCK_NAME)
                elif supported:
                    self.assertIsNone(process.poll())
                    spawned.assert_not_called()
                else:
                    # A caller without a verified managed lifecycle binding
                    # cannot replace a live process, even if it looks legacy.
                    self.assertIsNone(process.poll())
                    spawned.assert_not_called()
            self.assertEqual(self.store.get(duty["id"]), duty)
            self.assertEqual(self.store.get(prior["id"]), prior)
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
            process.stdout.close()

    def test_observer_error_after_fulfillment_cannot_reopen_duty(self):
        self.store.create("retire-done", "retire", {"pane": "w1:p1"},
                          {"target": "worker"})
        done = self.store.update("retire-done", state="complete", result="normal-exit",
                                 observation={"phase": "complete"}, cleanup="complete")
        after_error = self.store.update("retire-done", observer_error="observer-unavailable")
        self.assertEqual(after_error, done)

    def test_conditional_observation_preserves_claim_and_terminal_cancellation(self):
        self.store.create("retire-race", "retire", {"pane": "w1:p1"}, {"target": "peer"})
        claimed = self.store.claim_phase("retire-race", {"waiting"}, "exit-requested",
                                        extra={"foreground": {"pid": 42}})
        stale = self.store.update("retire-race", state="pending", expected_phases={"waiting"},
                                  observation={"phase": "waiting", "reason": "stale"})
        self.assertEqual(stale, claimed)
        cancelled = self.store.update("retire-race", state="cancelled",
                                      observation={"phase": "waiting", "reason": "cancelled"})
        self.assertEqual(self.store.update("retire-race", state="unknown", expected_phases={"waiting"},
                                          observation={"phase": "waiting"}), cancelled)
        self.assertIsNone(self.store.claim_phase("retire-race", {"waiting"}, "exit-requested"))

    def test_unreadable_binding_source_is_unknown(self):
        from peer_read_context import PeerReadContext

        jobs = self.root / "not-a-file"
        jobs.mkdir()
        work, state = obligations.bound_work_for_pane(
            "w1:p4", "codex", "thread-1", jobs=jobs,
            read_context=PeerReadContext(registry_append_only=True),
            registry_append_only=True)
        self.assertEqual((work, state), ((), "unknown"))
        ready = obligations.pane_readiness(
            server="fixture-server", pane="w1:p4", harness="codex",
            session_id="thread-1", pid_birth="pid:9@start:4",
            identity_verified=True, native_turn="idle",
            bound_work=work, bindings_state=state,
        )
        self.assertEqual((ready.state, ready.reason),
                         ("unknown", "registered-bindings-unavailable"))

    def test_invalid_utf8_binding_cannot_turn_missing_work_into_ready(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                raw = ("now\topen\trepo\t-\tchild\tattempt_id=att-child,"
                       f"harness={harness},parent_harness={harness},parent_sid=sid").encode()
                raw += b"\xff\n"
                self.assertEqual(len(raw.rstrip(b"\n").split(b"\t")), 6)
                self.jobs.write_bytes(raw)
                work, state = obligations.bound_work_for_pane(
                    "w1:p4", harness, "sid", jobs=self.jobs)
                self.assertEqual((work, state), ((), "unknown"))
                ready = obligations.pane_readiness(
                    server="fixture-server", pane="w1:p4", harness=harness,
                    session_id="sid", pid_birth="pid:9@start:4",
                    identity_verified=True, native_turn="idle",
                    bound_work=work, bindings_state=state)
                self.assertEqual((ready.state, ready.reason),
                                 ("unknown", "registered-bindings-unavailable"))
                self.assertEqual(self.jobs.read_bytes(), raw)

    def test_foreground_tag_binds_executor_even_when_it_also_owns_children(self):
        from dispatch_contract import ObservedAttemptLiveness
        jobs = self.root / "jobs.log"
        for harness in ("claude", "codex", "opencode"):
            jobs.write_text(
                f"now\topen\trepo\t-\texec\tattempt_id=att-exec,harness={harness},parent_sid=other\n"
                f"now\topen\trepo\t-\tchild\tattempt_id=att-child,parent_sid=sid,parent_harness={harness}\n")
            with split_patch("dispatch_contract.observed_attempt_liveness", return_value=
                            ObservedAttemptLiveness("alive", "fixture", "live", "fixture")):
                work, state = obligations.bound_work_for_pane(
                    "pane", harness, "sid", jobs=jobs, execution_attempt_ids=("att-exec",))
            self.assertEqual(state, "observed")
            self.assertEqual([(w.attempt_id, w.pane_relation) for w in work],
                             [("att-exec", "executor"), ("att-child", "parent")])
            # Input readiness ignores parent rows, so it never observes them.
            with split_patch("dispatch_contract.observed_attempt_liveness", return_value=
                            ObservedAttemptLiveness("alive", "fixture", "live", "fixture")), \
                 mock.patch("dispatch_terminal_commit.owner_completion_state",
                            wraps=__import__("dispatch_terminal_commit").owner_completion_state) as closure:
                work, state = obligations.bound_work_for_pane(
                    "pane", harness, "sid", jobs=jobs, execution_attempt_ids=("att-exec",),
                    include_parent=False)
            self.assertEqual([(w.attempt_id, w.pane_relation) for w in work], [("att-exec", "executor")])
            self.assertEqual(closure.call_count, 1)

    def test_a_parent_row_whose_lineage_cannot_be_read_makes_the_bindings_unknown(self):
        # RV-OWNS-TRI: unknown is neither this session's work nor "no work": readiness waits.
        from dispatch_contract import ObservedAttemptLiveness
        import dispatch_seat_handover
        jobs = self.root / "jobs.log"
        jobs.write_text(
            "now\topen\trepo\t-\texec\tattempt_id=att-exec,harness=codex,parent_sid=other\n"
            "now\topen\trepo\t-\tchild\tattempt_id=att-child,parent_sid=sid,parent_harness=codex\n")
        with split_patch("dispatch_contract.observed_attempt_liveness", return_value=
                        ObservedAttemptLiveness("alive", "fixture", "live", "fixture")), \
                mock.patch.object(dispatch_seat_handover, "owns", return_value=None):
            work, state = obligations.bound_work_for_pane(
                "pane", "codex", "sid", jobs=jobs, execution_attempt_ids=("att-exec",))
        self.assertEqual((work, state), ((), "unknown"))

    def test_foreground_tag_read_is_birth_checked_and_does_not_use_parent_tag(self):
        with split_patch("dispatch_contract._runtime_ancestry_proc_stat", return_value={"start": 7}), \
             mock.patch.object(Path, "read_bytes", return_value=b"AGENT_DISPATCH_ATTEMPT_ID=att-own\0"):
            self.assertEqual(obligations.execution_attempts_for_processes([{"pid": 123}]), ("att-own",))
        with split_patch("dispatch_contract._runtime_ancestry_proc_stat",
                        side_effect=[{"start": 7}, {"start": 8}]), \
             mock.patch.object(Path, "read_bytes", return_value=b"AGENT_DISPATCH_ATTEMPT_ID=att-own\0"):
            self.assertEqual(obligations.execution_attempts_for_processes([{"pid": 123}]), ())
        with split_patch("dispatch_contract._runtime_ancestry_proc_stat", return_value={"start": 7}), \
             mock.patch.object(Path, "read_bytes", side_effect=PermissionError()):
            with self.assertRaisesRegex(obligations.ObligationError, "pane-execution-unavailable"):
                obligations.execution_attempts_for_processes([{"pid": 123}])


_FAKE_HERDR = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
mode = os.environ.get("FAKE_HERDR_MODE", "idle")
target = argv[2] if len(argv) > 2 else "-"
info = {"result": {"agent": {"agent": "claude", "agent_session": {"value": "sid-fake"},
        "agent_status": "idle", "name": target, "pane_id": "w1:p9",
        "window_id": os.environ.get("FAKE_HERDR_WINDOW_ID", "window-fixture")},
        "type": "agent_info"}}
verb = argv[1] if len(argv) > 1 else ""
if verb == "process-info":
    print(json.dumps({"result": {"process_info": {
        "pane_id": argv[-1], "shell_pid": os.getppid(),
        "foreground_process_group_id": os.getppid(),
        "foreground_processes": [{"pid": os.getppid(), "argv": ["zsh"]}]}}}))
    sys.exit(0)
if verb == "wait" and mode == "held":
    with open(os.environ["FAKE_HERDR_FIFO"], "r") as fh:
        fh.read()
print(json.dumps(info))
sys.exit(0)
'''

_SCRUB_PREFIXES = ("AGENT_DISPATCH_", "AGENT_SESSION_", "AGENT_RUNTIME_",
                   "AGENT_THREAD_", "HERDR_")
_SCRUB_KEYS = ("AGENT_SESSION_ID", "AGENT_SESSION_ROLE", "CLAUDE_CODE_SESSION_ID",
               "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
               "OPENCODE_SESSION_ID", "OPENCODE_DISPATCH_SLUG",
               "AGENT_HERDR_SESSION")


class StewardRecoveryIntegrationTest(unittest.TestCase):
    """Actual steward/controller recovery: fixture transport, death, restart, display."""


def _fixture_env(root: Path, jobs: Path, state: Path, bindir: Path,
                 fifo: Path, session: str, mode: str) -> dict:
    """Fixture transport with inherited runtime/session/dispatch identities removed."""
    env = dict(os.environ)
    for key in tuple(env):
        if key.startswith(_SCRUB_PREFIXES):
            env.pop(key, None)
    for key in _SCRUB_KEYS:
        env.pop(key, None)
    env["AGENT_DISPATCH_JOBS"] = str(jobs)
    env["AGENT_PEER_LEDGER_ROOT"] = str(state)
    env["HOME"] = str(root / "home")
    env["CLAUDE_CODE_SESSION_ID"] = session
    env["FAKE_HERDR_MODE"] = mode
    env["FAKE_HERDR_FIFO"] = str(fifo)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    return env


class StewardRecoveryIntegrationTest(unittest.TestCase):
    """Actual steward/controller recovery: fixture transport, death, restart, display."""

    def setUp(self):
        # First registered, so it runs last: nothing this fixture started may
        # outlive it (a held fake `herdr agent wait` blocks on a FIFO forever).
        self.addCleanup(self._assert_no_survivors)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.touch()
        self.state = self.root / "peer-state"
        self.bindir = self.root / "fakebin"
        self.bindir.mkdir()
        fake = self.bindir / "herdr"
        fake.write_text(_FAKE_HERDR, encoding="utf-8")
        fake.chmod(0o755)
        self.fifo = self.root / "release.fifo"
        os.mkfifo(self.fifo)
        # Registered after the tmp-dir cleanup so it runs first (LIFO): observers
        # and their native wait children are gone before their directory is.
        self.addCleanup(fixture_processes.reap, str(self.root), fifo=str(self.fifo))
        self.session = "steward-obligation-1"
        self.saved_environ = dict(os.environ)
        self.addCleanup(self._restore_environ)
        self._children: list[int] = []
        self.addCleanup(self._reap_children)
        self._old_herdr_session = peer_steward._HERDR_SESSION
        peer_steward._HERDR_SESSION = None
        self.addCleanup(self._restore_herdr_session)

    def _restore_environ(self):
        os.environ.clear()
        os.environ.update(self.saved_environ)

    def _restore_herdr_session(self):
        peer_steward._HERDR_SESSION = self._old_herdr_session

    def _assert_no_survivors(self):
        survivors = fixture_processes.marked_processes(self.temp.name)
        if survivors:
            fixture_processes.reap(self.temp.name)
            self.fail(f"fixture processes outlived the test: {sorted(survivors)}")

    def _reap_children(self):
        for pid in self._children:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + 10
        remaining = set(self._children)
        while remaining and time.monotonic() < deadline:
            for pid in tuple(remaining):
                try:
                    waited, _ = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    remaining.discard(pid)
                    continue
                except OSError:
                    continue
                if waited:
                    remaining.discard(pid)
            time.sleep(0.02)

    def _apply_fixture_env(self, mode="held"):
        os.environ.clear()
        os.environ.update(_fixture_env(
            self.root, self.jobs, self.state, self.bindir,
            self.fifo, self.session, mode))

    def _arm_native_watch(self):
        watch_id = "native-watch-1"
        root = self.state / "peer-watches"
        root.mkdir(parents=True, exist_ok=True)
        from dispatch_contract import process_start_ticks
        pid = os.getpid()
        arm = {
            "schema_version": 1, "watch_id": watch_id, "target": "peer-a",
            "server": "default", "readiness_endpoint": "native:default",
            "agent": {"harness": "claude", "session_id": "sid-fake", "name": "peer-a",
                      "pane": "w1:p9", "pid": pid,
                      "pid_start": process_start_ticks(pid),
                      "pid_namespace": os.readlink(f"/proc/{pid}/ns/pid")},
            "steward": {"harness": "claude", "session_id": self.session},
            "steward_seat": None, "until": [], "initial_state": "working",
            "observer_protocol": 3, "watcher": {"pid": pid,
                "pid_start": process_start_ticks(pid)},
        }
        (root / f"{watch_id}.json").write_text(json.dumps(arm), encoding="utf-8")
        return watch_id, arm, root

    def test_unknown_lifetime_does_not_settle_a_native_watch(self):
        watch_id, arm, root = self._arm_native_watch()
        paths = peer_steward._watch_paths(watch_id, root)
        with mock.patch.object(peer_steward, "native_agent", return_value=None), \
             mock.patch.object(peer_steward._WatchCloseEvidence, "liveness", return_value="unknown"):
            self.assertIsNone(peer_steward._watch_close_reason(watch_id, arm,
                                                               peer_steward._WatchCloseEvidence()))
        self.assertFalse(paths.receipt.exists())

    def test_blocked_native_change_is_recorded_once_without_herdr(self):
        watch_id, arm, root = self._arm_native_watch()
        payload = {"result": {"agent": {"agent": "claude", "agent_status": "blocked",
            "agent_session": {"value": "sid-fake"}, "pane_id": "w1:p9", "pid": arm["agent"]["pid"],
            "pid_start": arm["agent"]["pid_start"], "pid_namespace": arm["agent"]["pid_namespace"]}}}
        store = obligations.ObligationStore(self.state)
        snapshot = {"watch_root": root, "watches": [(watch_id, arm)]}
        with mock.patch.object(peer_steward, "native_agent", return_value=payload) as observe, \
             mock.patch.object(peer_steward, "_wake_watch_observer", return_value=True) as wake:
            self.assertTrue(peer_steward._publish_watch_readiness(
                store, snapshot, read_context=None, incarnation="test-runner"))
            self.assertFalse(peer_steward._publish_watch_readiness(
                store, snapshot, read_context=None, incarnation="test-runner"))
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(wake.call_count, 1)
        observation = json.loads(peer_steward._watch_paths(watch_id, root).observation.read_text())
        self.assertEqual(observation["native_wait"]["agent_state"], "blocked")
        self.assertNotIn("herdr_exit", observation)

    def test_settling_confirmed_native_end_writes_one_receipt_without_wait_child(self):
        watch_id, arm, root = self._arm_native_watch()
        original_paths = peer_steward._watch_paths
        with mock.patch.object(peer_steward, "_watch_paths",
                               side_effect=lambda current, selected=None:
                               original_paths(current, selected or root)), \
             mock.patch.object(peer_steward, "_prepare_watch_notice", return_value=None):
            receipt = peer_steward._write_terminal_watch_receipt(watch_id, arm, "session-ended")
        self.assertEqual(receipt["state"], "session-ended")
        self.assertNotIn("herdr_exit", receipt)
        self.assertTrue(peer_steward._watch_paths(watch_id, root).receipt.exists())
        self.assertFalse((root / f"{watch_id}.observation.json").exists())

    def test_pending_native_watch_rows_reach_the_read_only_collector_body_free(self):
        watch_id, arm, root = self._arm_native_watch()
        store = obligations.ObligationStore(self.state)
        store.create("message-" + "r" * 32, "message",
                     {"server": "default", "pane": "w1:p9",
                      "harness": "claude", "session_id": "sid-fake"},
                     {"ref": "r" * 32, "body_digest": "d" * 64,
                      "target": "peer-a",
                      "to": {"harness": "claude", "session_id": "sid-fake"}})
        tools = str(_HERE.parent / "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        from fleet.collectors import peer_messages
        result = peer_messages.collect(state_roots=[str(self.state)])
        pending = result["by_session"][("claude", "sid-fake")]["pending_obligations"]
        kinds = {item["kind"] for item in pending}
        self.assertIn("watch", kinds)
        self.assertIn("message", kinds)
        for item in pending:
            self.assertLessEqual(set(item), {"kind", "state", "age_min", "ref"})


class CanonicalNoticeJoinTest(unittest.TestCase):
    """Real zero-attempt writer, current duty, common courier and native boundaries."""
    setUp = ObligationStoreTest.setUp
    tearDown = ObligationStoreTest.tearDown
    _native_first_write = ObligationStoreTest._native_first_write

    def notices(self, harness="claude", sid="canonical-A", count=1, *, label="trial", offset=0,
                exit_code=0, lineage=None, subject="compute run"):
        import session_notice
        records = []
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
             mock.patch.object(obligations, "request_dispatch_reconciliation", return_value=False):
            for index in range(offset, offset + count):
                run = f"host-20261025-12{index:02d}00-{label}"
                records.append(session_notice.notify(harness, sid, key="compute-run:" + run,
                    subject=subject, jobs=self.jobs, lineage=lineage,
                    text=f"run {run} on host ended with exit {exit_code}; read it with: compute-hosts tail {run}"))
        self.assertTrue(all(record["attempt_ids"] == [] and record["parent_attempt_id"] == ""
                            and record["row_revisions"] == {} for record in records))
        return records

    def duties(self, sid=None):
        return [duty for duty in self.store.list(kinds={"run-notice"}, states=obligations._PENDING_STATES | {"complete", "cancelled"})
                if sid is None or duty["intent"]["identity"]["storage_recipient"] == sid]

    def edge(self, harness, origin, target, *, source="tidy-clear"):
        import session_tidy
        session_tidy._append_ledger_entry(session_tidy.Seat("pane", "canonical-" + origin),
            {"event": "succession", "source": source, "harness": harness,
             "from": {"harness": harness, "sid": origin}, "sid": target, "ts": 1})

    def parent_row(self, sid, *, harness="claude", index=0):
        from route_identity import route_hash
        route = {"route_id": "rt-canonical-" + str(index), "nodes": [{"id": "execute"}]}
        route["route_hash"] = route_hash(route)
        path = self.root / (route["route_id"] + ".json")
        path.write_text(json.dumps(route))
        from harness_capabilities import parent_completion
        meta = {"attempt_schema_version": "2", "attempt_id": "att-canonical-" + str(index),
            "parent_sid": sid, "parent_harness": harness, "harness": harness,
            "parent_completion_delivery": parent_completion(harness)["carrier"],
            "dispatch_depth": "1", "worker_type": "owner", "registered_worker": "1",
            "route_file": str(path), "route_id": route["route_id"],
            "route_hash": route["route_hash"], "route_node": "execute"}
        with self.jobs.open("a") as handle:
            handle.write("now\topen\t/fixture\t/fixture\towner\t" +
                         ",".join(key + "=" + value for key, value in meta.items()) + "\n")
        return meta

    def courier(self, harness, sid, *, receive=False):
        import contextlib
        from types import SimpleNamespace
        @contextlib.contextmanager
        def native():
            peer = peer_steward.peer_message
            sent = []
            def prepare(args, *, expected_recipient, on_prepared, producer_binding):
                body = Path(args.body_file).read_text()
                wire, ref = peer.prepare_peer_message(body,
                    {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                    {"harness": expected_recipient[0], "session_id": expected_recipient[1]},
                    defer=True, refs=args.ref, producer_binding=producer_binding)
                on_prepared(ref)
                sent.append(peer._read_pending(ref))
                if receive:
                    self.assertEqual(peer.receive_peer_message(wire, {
                        "harness": expected_recipient[0], "session_id": expected_recipient[1]}), 0)
                return 0 if receive else 3
            census = {"result": {"agents": [{"agent": harness, "pane_id": "w1:pCanonical",
                      "agent_session": {"value": sid}}]}}
            with mock.patch.object(peer_steward, "_herdr_argv", return_value=["private-herdr"]), \
                 mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                    returncode=0, stdout=json.dumps(census))), \
                 mock.patch.object(peer_steward, "_resolve_target", return_value=(harness, sid)), \
                 mock.patch.object(peer_steward, "cmd_prompt", side_effect=prepare):
                yield sent
        return native()

    def transfer(self, harness="claude", sid="canonical-A", count=1, *, old_schema=False, referenced=False):
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep
        records = self.notices(harness, sid, count)
        by_id = {duty["intent"]["delivery_id"]: duty for duty in self.duties(sid)}
        duties = [by_id[record["delivery_id"]] for record in records]
        claimed = [pending.claim(self.root, sid, record["delivery_id"],
            claim_owner="retained-rewake:" + duty["id"], lease_seconds=30, jobs=self.jobs)
            for record, duty in zip(records, duties)]
        body = sweep.delivery_context([(self.root, [{**record, sweep.STORAGE_KEY: sid,
            sweep.IDENTITY_KEY: pending.received_ack_identity(record, sid, record["delivery_id"])}
            for record in claimed])])
        recipient = {"harness": harness, "session_id": sid}
        if old_schema:
            self.assertEqual(count, 1)
            intent = duties[0]["intent"]
            producer = {"schema": "retained-runtime-notice-v1", "jobs": str(self.jobs),
                "duty_id": duties[0]["id"], "recipient": recipient,
                **{key: intent[key] for key in ("carrier", "delivery_id", "receipt_digest", "route_id", "route_node")}}
        else:
            producer = {"schema": "session-notice-runtime-v1", "jobs": str(self.jobs),
                "duty_id": duties[0]["id"], "recipient": recipient,
                "records": [{"duty_id": duty["id"], "storage_sid": sid,
                    "delivery_id": record["delivery_id"], "receipt_digest": record["receipt_digest"]}
                    for record, duty in zip(records, duties)]}
        refs = [value for record, duty in zip(records, duties) for value in (duty["id"], record["delivery_id"])]
        peer = peer_steward.peer_message
        with mock.patch.object(peer, "_reference_access_evidence_valid", return_value=referenced):
            wire, ref = peer.prepare_peer_message(body + ("\n" + "padding " * 400 if referenced else ""),
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                recipient, defer=True, refs=refs, producer_binding=producer)
        for duty in duties:
            self.store.update(duty["id"], observation={"transfer_ref": ref,
                "transfer_bindings": {ref: producer}, "producer_binding": producer})
        return ref, recipient, claimed, duties

    def test_confirmed_successor_uses_one_original_duty_on_all_harnesses(self):
        from dispatch_seat_handover import record_recipient_binding
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                old, current = "canonical-" + harness, "current-" + harness
                record, = self.notices(harness, old)
                duty, = self.duties(old)
                self.edge(harness, old, current)
                self.assertEqual(record_recipient_binding(record, old, harness=harness), (harness, current))
                self.assertEqual(obligations._ordinary_notice_target(duty["intent"]["identity"],
                    duty["intent"]["carrier"]), (harness, current, old))
                with self.courier(harness, current, receive=True) as sent:
                    peer_steward._reconcile_obligations(self.store, [duty])
                self.assertEqual(len(sent), 1)
                self.assertIn(record["delivery_id"], sent[0]["text"])
                self.assertEqual(self.store.get(duty["id"])["state"], "complete")
                self.assertEqual(len(self.duties(old)), 1)

    def test_provenance_retire_and_tidy_share_original_storage_and_one_courier(self):
        import dispatch_seat_handover as handover
        import dispatch_pending_delivery as pending
        import session_tidy as tidy
        old, holder, current = "provenance-codex", "retired-claude", "tidied-claude"
        record, = self.notices("codex", old)
        duty, = self.duties(old)
        frozen = pending.received_ack_identity(record, old, record["delivery_id"])
        seat = tidy.Seat("pane", "provenance-retire")
        tidy._append_ledger_entry(seat, {"event": "handover", "source": "retire",
            "from": {"harness": "codex", "sid": old}, "harness": "claude",
            "sid": holder, "bindings": [], "ts": 2})
        self.edge("claude", holder, current)
        self.assertEqual(handover.record_recipient_binding(record, old, harness="claude"),
                         ("claude", current))
        with mock.patch.object(handover, "pane_seat", return_value=seat):
            sources = dict(handover.storage_recipients(current, harness="claude"))
        self.assertIn(old, sources)
        self.assertTrue(getattr(sources[old], "lineage_notice", False))
        self.assertEqual(sources[old], frozenset(), "retire does not grant unbound jobs")
        with self.courier("claude", current, receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, [duty])
        self.assertEqual(len(sent), 1)
        settled = pending.read(self.root, old, record["delivery_id"])
        self.assertEqual(settled["state"], "acked")
        self.assertEqual(pending.received_ack_identity(settled, old, record["delivery_id"]), frozen)
        self.assertEqual(self.store.get(duty["id"])["state"], "complete")
        self.assertEqual(len(self.duties(old)), 1)

    def test_provenance_retire_fork_never_restores_original_or_changes_exact_job_holder(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        old, holder = "provenance-fork-A", "provenance-fork-B"
        record, = self.notices("codex", old)
        meta = self.parent_row(old, harness="codex", index=90)
        binding = {"jobs": str(self.jobs), "route": meta["route_id"],
            "hash": meta["route_hash"], "node": "execute", "attempt": meta["attempt_id"], "parent": old}
        tidy._append_ledger_entry(tidy.Seat("pane", "exact-job"),
            {"event": "handover", "source": "retire", "harness": "codex",
             "sid": "exact-job-Z", "from": old, "bindings": [binding], "ts": 1})
        tidy._append_ledger_entry(tidy.Seat("pane", "provenance-fork"),
            {"event": "handover", "source": "retire", "harness": "claude",
             "sid": holder, "from": {"harness": "codex", "sid": old}, "bindings": [], "ts": 2})
        self.edge("claude", holder, "provenance-fork-C")
        self.edge("claude", holder, "provenance-fork-D")
        self.assertIsNone(handover.record_recipient_binding(record, old, harness="codex"))
        self.assertEqual(handover.effective_parent(meta, self.jobs), "exact-job-Z")
        self.assertEqual(handover.effective_parent_harness(meta, self.jobs), "codex")
        duty, = self.duties(old)
        with self.courier("codex", old, receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, [duty])
        self.assertEqual(sent, [])

    def test_discovery_of_provenance_notice_from_legacy_retire_without_registry_or_duty(self):
        import session_tidy as tidy
        import dispatch_pending_delivery as pending
        old, current = "legacy-retire-discovery-codex", "legacy-retire-discovery-claude"
        record, = self.notices("codex", old)
        duty, = self.duties(old)
        original = pending.read(self.root, old, record["delivery_id"])
        (self.store.root / (duty["id"] + ".json")).unlink()
        self.jobs.unlink()  # Only this fixture's empty registry.
        tidy._append_ledger_entry(tidy.Seat("pane", "legacy-retire-discovery"), {
            "event": "handover", "source": "retire", "from": old,
            "harness": "claude", "sid": current, "bindings": [], "ts": 1})
        self.assertTrue(peer_steward._discover_session_notice_duties(self.store))
        self.assertEqual([item["id"] for item in self.duties(old)], [duty["id"]])
        self.assertEqual(pending.read(self.root, old, record["delivery_id"]), original)
        with self.courier("claude", current, receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties(old))
        self.assertEqual(len(sent), 1)
        self.assertEqual(pending.read(self.root, old, record["delivery_id"])["state"], "acked")

    def _intermediate_retire_notice(self, harness, *, first_source, converging=False):
        import dispatch_seat_handover as handover
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep
        import session_tidy as tidy
        prefix = "intermediate-" + first_source + "-" + harness
        old, intermediate, current = (prefix + suffix for suffix in ("-A", "-B", "-C"))
        record, = self.notices(harness, intermediate)
        duty, = self.duties(intermediate)
        path = pending.record_path(self.root, intermediate, record["delivery_id"])
        original = path.read_bytes()
        identity = pending.received_ack_identity(record, intermediate, record["delivery_id"])
        (self.store.root / (duty["id"] + ".json")).unlink()  # Require real discovery.
        meta = self.parent_row(old, harness=harness, index=100 + len(self.duties()))
        binding = handover.binding_of(self.jobs, meta)
        self.assertEqual(binding["parent"], old)
        seat = tidy.Seat("pane", prefix)
        if first_source == "tidy-clear":
            self.edge(harness, old, intermediate)
        else:
            tidy._append_ledger_entry(seat, dict(event="handover", source="retire",
                harness=harness, sid=intermediate, bindings=[binding], ts=1, **{"from": old}))
        if converging:
            # Independently retired work can join an existing clear-chain holder.
            retired = prefix + "-retired"
            tidy._append_ledger_entry(seat, dict(event="handover", source="retire",
                harness=harness, sid=intermediate, bindings=[], ts=1.5, **{"from": retired}))
        # The inherited job's parent stays A even though this retire originates at B.
        tidy._append_ledger_entry(seat, dict(event="handover", source="retire",
            harness=harness, sid=current, bindings=[binding], ts=2, **{"from": intermediate}))
        for origin in (old, intermediate):
            self.assertEqual(handover.resolve_recipient("seat-successor", session=origin,
                             harness=harness).state, "confirmed")
            self.assertEqual(handover.session_successor(origin), (current, harness))
            self.assertEqual(handover.session_successor(origin, harness=harness), (current, harness))
        self.assertEqual(handover.effective_parent(meta, self.jobs), current)
        self.assertEqual(handover.record_recipient_binding(record, intermediate, harness=harness),
                         (harness, current))
        with mock.patch.object(handover, "pane_seat", return_value=seat):
            scopes = dict(handover.storage_recipients(current, harness=harness))
            self.assertEqual(scopes[old], {meta["attempt_id"]})
            self.assertEqual(scopes[intermediate], frozenset(), "B grants notices, not A's jobs")
            self.assertTrue(scopes[intermediate].lineage_notice)
            if converging:
                self.assertEqual(scopes[retired], frozenset(), "Retire convergence grants no unbound jobs")
                self.assertTrue(scopes[retired].lineage_notice)
            addressed, _count = sweep.addressed_records(self.root, record["recipient_kind"], current)
        self.assertEqual([(item[sweep.STORAGE_KEY], item["delivery_id"]) for item in addressed],
                         [(intermediate, record["delivery_id"])])
        self.assertTrue(peer_steward._discover_session_notice_duties(self.store))
        self.assertEqual([item["id"] for item in self.duties(intermediate)], [duty["id"]])
        # Discovery preserves all original bytes, including claim/lease/fence/ACK state.
        self.assertEqual(path.read_bytes(), original)
        self.assertIsNone(pending.read_submission_fence(self.root, intermediate, record["delivery_id"],
            expected_identity=pending.submission_fence_identity(record, current)))
        with mock.patch.object(pending, "claim", wraps=pending.claim) as claims, \
             mock.patch.object(pending, "ack_received", wraps=pending.ack_received) as acks, \
             self.courier(harness, current, receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties(intermediate))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["producer_binding"]["records"], [{"duty_id": duty["id"],
            "storage_sid": intermediate, "delivery_id": record["delivery_id"],
            "receipt_digest": record["receipt_digest"]}])
        self.assertTrue(claims.call_args_list)
        self.assertTrue(acks.call_args_list)
        for call in claims.call_args_list + acks.call_args_list:
            self.assertEqual(call.args[:3], (self.root, intermediate, record["delivery_id"]))
        settled = pending.read(self.root, intermediate, record["delivery_id"])
        self.assertEqual(settled["state"], "acked")
        self.assertEqual(pending.received_ack_identity(settled, intermediate, record["delivery_id"]), identity)
        self.assertEqual(self.store.get(duty["id"])["state"], "complete")
        for sid in (old, current):
            self.assertIsNone(pending.read(self.root, sid, record["delivery_id"]))

    def test_intermediate_notice_after_two_legacy_retires_keeps_original_storage(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self._intermediate_retire_notice(harness, first_source="retire")

    def test_intermediate_notice_after_tidy_then_legacy_retire_keeps_original_storage(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self._intermediate_retire_notice(harness, first_source="tidy-clear")

    def test_accepted_retire_convergence_keeps_notice_storage_and_ack(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self._intermediate_retire_notice(harness, first_source="tidy-clear", converging=True)

    def test_sid_only_successor_refuses_same_sid_in_two_qualified_incoming_targets(self):
        import dispatch_seat_handover as handover
        sid = "ambiguous-incoming-target"
        self.edge("claude", "claude-origin", sid)
        self.edge("codex", "codex-origin", sid)
        with self.assertRaisesRegex(OSError, "notice-lineage-unresolved"):
            handover.session_successor(sid)
        for harness in ("claude", "codex"):
            self.assertEqual(handover.session_successor(sid, harness=harness), ("", ""))

    def test_legacy_retire_successor_refuses_fork_merge_cycle_and_unreadable(self):
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        for kind in ("fork", "merge", "cycle", "unreadable"):
            with self.subTest(kind=kind):
                old, middle, current = (kind + "-legacy-" + suffix for suffix in ("A", "B", "C"))
                seat = tidy.Seat("pane", kind + "-legacy-control")
                pairs = [(old, middle), (middle, current)]
                if kind != "unreadable":
                    pairs.append({"fork": (middle, current + "-other"),
                                  "merge": (old + "-other", current), "cycle": (current, old)}[kind])
                for ts, (origin, target) in enumerate(pairs):
                    # A true conversation merge has two ordinary incoming edges.
                    # Accepted retire fan-in is covered by the delivery test above.
                    source = "clear" if kind == "merge" and ts >= 1 else "retire"
                    tidy._append_ledger_entry(seat, dict(event="handover", source=source,
                        harness="codex", sid=target, bindings=[], ts=ts, **{"from": origin}))
                if kind == "unreadable":
                    tidy._ledger_path(seat).write_bytes(b"{unreadable")
                for origin in (old, middle, current):
                    for harness in (None, "codex"):
                        if kind == "fork" and origin == current:
                            # SID-only lookup also supplies the known harness;
                            # qualified lookup reports no further handover.
                            expected = (current, "codex") if harness is None else ("", "")
                            self.assertEqual(handover.session_successor(origin, harness=harness), expected)
                        else:
                            with self.assertRaises(OSError):
                                handover.session_successor(origin, harness=harness)

    def test_provenance_same_sid_in_another_harness_does_not_transfer_authority(self):
        import dispatch_seat_handover as handover
        sid = "same-sid-two-harnesses"
        record, = self.notices("codex", sid)
        self.edge("claude", sid, "claude-only-successor")
        self.assertEqual(handover.record_recipient_binding(record, sid, harness="codex"),
                         ("codex", sid))
        self.edge("codex", sid, "codex-only-successor")
        self.assertEqual(handover.record_recipient_binding(record, sid, harness="codex"),
                         ("codex", "codex-only-successor"))

    def test_current_watch_producer_keeps_ordinary_family_grouping(self):
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("canonical_watch_producer", _HERE / "compute-hosts.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
             mock.patch.object(obligations, "request_dispatch_reconciliation", return_value=False):
            for index in range(4):
                run = f"host-20261025-12{index:02d}00-trial"
                directory = self.root / "private-ended-runs" / run
                directory.mkdir(parents=True)
                (directory / "meta.json").write_text(json.dumps({"run_id": run, "host": "host",
                    "provenance": {"session": {"harness": "claude", "id": "canonical-A"}}}))
                (directory / "exit_code").write_text("0")
                self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(directory)), now=lambda: 0,
                    sleep=lambda _seconds: self.fail("fixture is already ended")), 0)
        duties = self.duties()
        self.assertEqual(len(duties), 4)
        with self.courier("claude", "canonical-A", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, duties)
        self.assertEqual(len(sent), 1)
        # Four metric-less normal ends: quiet, so one routine line (the launching session
        # itself still gets the delivery: only a supervisor's quiet notices wait).
        self.assertIn("Routine, nothing to do (4 runs): 4 ended normally (4 short or without metrics)",
                      sent[0]["text"])
        self.assertEqual(sent[0]["text"].count("HEARTING_RECEIPT_V1 "), 4)
        self.assertTrue(all(duty["intent"]["delivery_id"] in sent[0]["text"] for duty in duties))

    def _ended_runs(self, sid, runs):
        """The real `compute-hosts` end watch for runs `[(run id, catalog name or None, exit)]`
        that already ended, their names registered in a real experiment catalog."""
        import artifact_admission as admission
        import experiment_catalog as catalog
        import dispatch_pending_delivery as pending
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("canonical_named_producer", _HERE / "compute-hosts.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        artifact = self.root / "named-artifacts"
        artifact.mkdir()
        admission.ensure_root_identity(artifact)
        conditions = [{"display_name": name, "refs": {"runs": [{"run_id": run}]}}
                      for run, name, _code in runs if name]
        catalog.run_write(artifact, lambda ctx: catalog.op_register(ctx, {"conditions": conditions}),
                          now=1_790_000_000.0)
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
             mock.patch.object(obligations, "request_dispatch_reconciliation", return_value=False):
            for run, _name, code in runs:
                directory = self.root / "named-ended-runs" / run
                directory.mkdir(parents=True)
                (directory / "meta.json").write_text(json.dumps({
                    "run_id": run, "host": "host", "artifact_root": str(artifact),
                    "provenance": {"session": {"harness": "claude", "id": sid}}}))
                (directory / "exit_code").write_text(f"{code}\n")
                self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(directory)), now=lambda: 0,
                    sleep=lambda _seconds: self.fail("fixture is already ended")), 0)
        return {pending.read(self.root, sid, duty["intent"]["delivery_id"])["receipt"]["key"].split(":")[1]:
                pending.read(self.root, sid, duty["intent"]["delivery_id"]) for duty in self.duties(sid)}

    def test_a_run_named_like_a_normal_end_that_failed_is_still_a_failure(self):
        # RV-PR1618 P1: a catalog name holding normal-end words, a signal end and a plain failure
        # stay failures: they wake, are shown first, and are never counted as normal ends.
        import session_notice
        runs = [("host-20261114-120000-a", "baseline ended with exit 0", 6),
                ("host-20261114-120100-b", "status=succeeded; exit=0", -9),
                ("host-20261114-120200-c", None, 137),
                ("host-20261114-120300-d", "정상 대조", 0)]
        records = self._ended_runs("named-A", runs)
        self.assertEqual(len(records), 4)
        self.assertTrue(records["host-20261114-120000-a"]["receipt"]["text"].startswith(
            "baseline ended with exit 0: run host-20261114-120000-a on host ended with exit 6"))
        for run, _name, code in runs:
            with self.subTest(run=run):
                kind = session_notice.classify(records[run]["receipt"])
                self.assertEqual(kind, session_notice.ROUTINE if code == 0 else session_notice.ATTENTION)
                self.assertIs(session_notice.wakes_resting_recipient(records[run]), code != 0)
        with self.courier("claude", "named-A", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties("named-A"))
        self.assertEqual(len(sent), 1)
        body = sent[0]["text"]
        self.assertIn("Needs attention (3), shown first:", body)
        for words in ("ended with exit 6", "ended with exit -9", "ended with exit 137"):
            self.assertLess(body.index(words), body.index("Other notices:"))
        self.assertIn("Routine, nothing to do (1 run): 1 ended normally", body)
        self.assertEqual(body.count("HEARTING_RECEIPT_V1 "), 4)
        self.assertTrue(all(record["delivery_id"] in body for record in records.values()))

    def test_an_experiment_named_like_a_normal_end_that_failed_is_still_a_failure(self):
        # The same for an experiment's final: its end is read from the runner's state, not the
        # name, and the name's look-alike `status=…; exit=…` is not rewritten as the run's state.
        import dispatch_pending_delivery as pending
        import resource_progress
        import session_notice
        name = "baseline ended with exit 0; status=succeeded; exit=0"
        public = self.root / "named-public"
        public.mkdir()
        run = {"run_id": "named-final", "artifact_root": str(public), "started_at": 0,
               "jobs": str(self.jobs), "session": {"harness": "claude", "id": "named-B"}}
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
             mock.patch.object(obligations, "request_dispatch_reconciliation", return_value=False), \
             mock.patch.object(resource_progress, "_experiment_lines", return_value=[name]):
            resource_progress.observe_experiment(
                {**run, "status": "failed", "exit_code": 6, "ended_at": 7500}, self.root / "registry.json",
                7500, started_at=0, status="failed", final=True)
        duty, = self.duties("named-B")
        record = pending.read(self.root, "named-B", duty["intent"]["delivery_id"])
        self.assertTrue(record["receipt"]["text"].startswith(name + "; run=named-final"))
        self.assertIn("status=failed; exit=6", record["receipt"]["text"])
        self.assertEqual(record["receipt"]["subject"], "experiment final (1/1)")
        for state in (None, {"status": "failed", "exit_code": 6}):
            with self.subTest(run_state=state), mock.patch.object(session_notice, "_run_state", return_value=state):
                self.assertEqual(session_notice.classify(record["receipt"]), session_notice.ATTENTION)
                self.assertTrue(session_notice.wakes_resting_recipient(record))
        with self.courier("claude", "named-B", receive=True) as sent, \
             mock.patch("dispatch_session_sweep._experiment_run_state",
                        return_value={"status": "failed", "exit_code": 6}):
            peer_steward._reconcile_obligations(self.store, self.duties("named-B"))
        self.assertEqual(len(sent), 1)
        body = sent[0]["text"]
        self.assertLess(body.index("Needs attention (1), shown first:"), body.index("status=failed; exit=6"))
        self.assertIn(name + "; run=named-final", body)
        self.assertNotIn("Routine, nothing to do", body)

    def _observed_failure(self, sid, run_id):
        """The real observer: a normal checkpoint at 7200 s, then the run fails with exit 6 at 7500 s
        before the checkpoint was delivered (RV-PR1618 `real-produced-checkpoint-then-failed`)."""
        import dispatch_pending_delivery as pending
        import resource_progress
        public = self.root / ("public-" + run_id)
        public.mkdir()
        run = {"run_id": run_id, "artifact_root": str(public), "started_at": 0,
               "jobs": str(self.jobs), "session": {"harness": "claude", "id": sid}}
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
             mock.patch.object(obligations, "request_dispatch_reconciliation", return_value=False):
            resource_progress.observe_experiment(run, self.root / (run_id + ".json"), 7200,
                                                 started_at=0, status="running")
            resource_progress.observe_experiment(
                {**run, "status": "failed", "exit_code": 6, "ended_at": 7500}, self.root / (run_id + ".json"),
                7500, started_at=0, status="failed", final=True)
        return [pending.read(self.root, sid, duty["intent"]["delivery_id"]) for duty in self.duties(sid)]

    def _notice(self, sid, key, subject, text):
        import session_notice
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
             mock.patch.object(obligations, "request_dispatch_reconciliation", return_value=False):
            return session_notice.notify("claude", sid, key=key + ":1:claude:" + sid, subject=subject,
                                         text=text, jobs=self.jobs)

    def test_a_failed_run_is_not_also_counted_as_running_normally(self):
        # RV-PR1618 P2: the failure outranks the same run's earlier normal checkpoint, in either order.
        import dispatch_session_sweep as sweep
        import session_notice
        records = self._observed_failure("failed-A", "checkpoint-e662256f")
        self.assertEqual(sorted(record["receipt"]["key"].split(":")[2] for record in records),
                         ["checkpoint", "final"])
        with mock.patch.object(session_notice, "_run_state", return_value={"status": "failed", "exit_code": 6}):
            with self.courier("claude", "failed-A", receive=True) as sent:
                peer_steward._reconcile_obligations(self.store, self.duties("failed-A"))
            self.assertEqual(len(sent), 1)
            body = sent[0]["text"]
            self.assertIn("Needs attention (1), shown first:", body)
            self.assertIn("status=failed; exit=6", body)
            self.assertNotIn("Routine, nothing to do", body)
            self.assertNotIn("still running normally", body)
            self.assertNotIn("Other notices:", body)
            self.assertEqual(body.count("HEARTING_RECEIPT_V1 "), 2)
            self.assertTrue(all(record["delivery_id"] in body for record in records))
            # The order the records come in does not matter.
            rows = [{**record, sweep.STORAGE_KEY: "failed-A"} for record in records]
            self.assertEqual(sweep.delivery_context([(self.root, rows)]),
                             sweep.delivery_context([(self.root, list(reversed(rows)))]))
        # The failure written first and an old checkpoint of the same run after it: the same.
        failed = self._notice("failed-B", "experiment:late:final:late", "experiment final (1/1)",
                              "run=late; status=failed; exit=6")
        late = self._notice("failed-B", "experiment:late:checkpoint:late:7200", "experiment checkpoint, quiet (1/1)",
                            "run=late; ETA unknown")
        with self.courier("claude", "failed-B", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties("failed-B"))
        body = sent[0]["text"]
        self.assertIn("Needs attention (1), shown first:", body)
        self.assertNotIn("Routine, nothing to do", body)
        self.assertEqual(body.count("HEARTING_RECEIPT_V1 "), 2)
        self.assertTrue(all(record["delivery_id"] in body for record in (failed, late)))

    def test_the_routine_line_counts_only_runs_without_a_failure_or_attention(self):
        # How one delivery counts a run it holds more than once (RV-PR1618 P2):
        #   failed end + normal checkpoint     -> not counted (the failure outranks it, any order)
        #   attention + later normal checkpoint -> not counted in this delivery (the order of an
        #       attention and a checkpoint cannot be told; a later delivery counts the run again)
        #   re-posted attention + checkpoint    -> not counted
        #   attention + normal end              -> counted once, as ended (an end is the last word)
        #   normal checkpoint + normal end      -> counted once, as ended
        import dispatch_session_sweep as sweep
        sid = "mixed-A"
        records = self._observed_failure(sid, "failed-run")
        notices = {
            "recovered-attention": self._notice(sid, "experiment:recovered:attention:recovered:abc",
                                                "experiment attention (1/1)", "run=recovered; loss NaN"),
            "recovered-checkpoint": self._notice(sid, "experiment:recovered:checkpoint:recovered:7200",
                                                 "experiment checkpoint (1/1)", "run=recovered; loss 0.4"),
            "reposted-attention": self._notice(sid, "experiment:reposted:attention-checkpoint:reposted:7200:abc",
                                               "experiment attention (1/1)", "run=reposted; ETA grew"),
            "reposted-checkpoint": self._notice(sid, "experiment:reposted:checkpoint:reposted:3600",
                                                "experiment checkpoint (1/1)", "run=reposted; loss 0.5"),
            "ended-attention": self._notice(sid, "experiment:ended:attention:ended:abc",
                                            "experiment attention (1/1)", "run=ended; loss NaN"),
            "ended-final": self._notice(sid, "experiment:ended:final:ended", "experiment final, quiet (1/1)",
                                        "run=ended; status=succeeded; exit=0"),
            "both-checkpoint": self._notice(sid, "experiment:both:checkpoint:both:3600",
                                            "experiment checkpoint (1/1)", "run=both; loss 0.3"),
            "both-final": self._notice(sid, "experiment:both:final:both", "experiment final, quiet (1/1)",
                                       "run=both; status=succeeded; exit=0"),
            "running": self._notice(sid, "experiment:running:checkpoint:running:3600",
                                    "experiment checkpoint (1/1)", "run=running; loss 0.2"),
        }
        records += list(notices.values())
        rows = [{**record, sweep.STORAGE_KEY: sid} for record in records]
        layout = sweep._notice_layout([(self.root, row) for row in rows])
        self.assertEqual(layout["routine_line"],
                         "Routine, nothing to do (3 runs): 2 ended normally, 1 still running normally "
                         "(2 short or without metrics) -- both, ended, running")
        body = sweep.delivery_context([(self.root, rows)])
        self.assertEqual(body, sweep.delivery_context([(self.root, list(reversed(rows)))]))
        self.assertIn("Needs attention (3), shown first:", body)
        self.assertEqual(body.count("HEARTING_RECEIPT_V1 "), len(rows))
        self.assertTrue(all(row["delivery_id"] in body for row in rows))
        # An outranked notice's receipt rides right under its run's entry, never on the routine line.
        lines = body.splitlines()
        for host, held in (("recovered-attention", "recovered-checkpoint"),
                           ("reposted-attention", "reposted-checkpoint")):
            at = next(index for index, line in enumerate(lines)
                      if line.startswith("- ") and notices[host]["receipt"]["text"] in line)
            self.assertIn(notices[held]["delivery_id"], lines[at + 2])
        self.assertNotIn("run=recovered; loss 0.4", body)
        self.assertNotIn("run=reposted; loss 0.5", body)
        # The render order keeps each held notice next to its run's entry when a delivery is split.
        keys = sweep._render_keys([(self.root, rows)])
        ordered = sorted(rows, key=lambda row: keys[id(row)])
        position = {row["delivery_id"]: index for index, row in enumerate(ordered)}
        for host, held in (("recovered-attention", "recovered-checkpoint"),
                           ("reposted-attention", "reposted-checkpoint")):
            self.assertEqual(position[notices[held]["delivery_id"]], position[notices[host]["delivery_id"]] + 1)

    def test_a_checkpoint_joins_the_routine_line_and_an_unrecognized_event_keeps_its_own(self):
        import session_notice
        records = self.notices(count=3)
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            for event in ("checkpoint", "exit"):
                records.append(session_notice.notify("claude", "canonical-A", jobs=self.jobs,
                    key="experiment:own-run:" + event + ":1:claude:canonical-A",
                    subject="experiment " + event + " (1/1)", text="own-run " + event + ": keep metrics and timing"))
        with self.courier("claude", "canonical-A", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties())
        self.assertEqual(len(sent), 1)
        body = sent[0]["text"]
        # The normal checkpoint and the three normal compute ends are one routine line.
        self.assertIn("Routine, nothing to do (4 runs): 3 ended normally, 1 still running normally", body)
        self.assertNotIn("experiment checkpoint (1/1): own-run checkpoint", body)
        self.assertIn("experiment exit (1/1): own-run exit: keep metrics and timing", body)
        self.assertEqual(body.count("HEARTING_RECEIPT_V1 "), 5)
        self.assertTrue(all(record["delivery_id"] in body for record in records))

    def test_grouping_keeps_experiments_failures_unknown_and_every_marker(self):
        import session_notice
        records = self.notices(count=3) + self.notices(count=3, label="other")
        records += self.notices(offset=10, exit_code=1)
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            records.append(session_notice.notify("claude", "canonical-A", key="unknown", subject="compute run",
                text="unclassified exit observation", jobs=self.jobs))
        with self.courier("claude", "canonical-A", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties())
        self.assertEqual(len(sent), 1)
        body = sent[0]["text"]
        # The failure first, the unclassified notice on its own line, the six normal ends one line.
        self.assertLess(body.index("Needs attention (1), shown first:"), body.index("ended with exit 1"))
        self.assertLess(body.index("ended with exit 1"), body.index("Other notices:"))
        self.assertLess(body.index("unclassified exit observation"), body.index("Routine, nothing to do"))
        self.assertIn("Routine, nothing to do (6 runs): 6 ended normally -- ", body)
        self.assertEqual(body.count("HEARTING_RECEIPT_V1 "), 8)
        self.assertTrue(all(record["delivery_id"] in body for record in records))

    def test_a_names_exit_zero_cannot_hide_an_unreadable_real_end(self):
        # RV-PR1618-R2: the name repeats this run's end phrase with exit 0, the real end says `None`.
        import session_notice
        records = self.notices(count=1)
        run = "host-20261025-120000-named"
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            records.append(session_notice.notify("claude", "canonical-A", key="compute-run:" + run,
                subject="compute run", jobs=self.jobs,
                text=f"baseline: run {run} on host ended with exit 0: run {run} on host ended with exit None; "
                     f"read it with: compute-hosts tail {run}"))
        self.assertEqual(session_notice.classify(records[1]["receipt"]), session_notice.ATTENTION)
        self.assertTrue(session_notice.wakes_resting_recipient(records[1]))
        with self.courier("claude", "canonical-A", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties())
        self.assertEqual(len(sent), 1)
        body = sent[0]["text"]
        self.assertIn("Needs attention (1), shown first:", body)
        self.assertIn(f"run {run} on host ended with exit None", body)
        self.assertTrue(all(record["delivery_id"] in body for record in records))

    def test_a_supervisors_quiet_notices_wait_and_ride_its_next_attention(self):
        import dispatch_pending_delivery as pending
        meta = self.parent_row("A")
        parent = {"kind": "attempt-parent", "harness": "claude", "session_id": "A",
                  "attempt_id": meta["attempt_id"]}
        quiet = self.notices(sid="A", count=2, label="check", lineage=parent,
                             subject="compute run, quiet")
        # Two short check runs of the owner ended normally: no turn of their own.
        with self.courier("claude", "A", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties("A"))
        self.assertEqual(sent, [])
        self.assertTrue(all(pending.read(self.root, "A", record["delivery_id"])["state"] == "pending"
                            for record in quiet))
        # A failure arrives: it is sent at once, first, and the quiet ones ride along on one line.
        failed, = self.notices(sid="A", label="train", offset=5, exit_code=6, lineage=parent)
        with self.courier("claude", "A", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties("A"))
        self.assertEqual(len(sent), 1)
        body = sent[0]["text"]
        self.assertLess(body.index("Needs attention (1), shown first:"), body.index("ended with exit 6"))
        self.assertLess(body.index("ended with exit 6"),
                        body.index("Routine, nothing to do (2 runs): 2 ended normally (2 short or without metrics)"))
        self.assertEqual(body.count("HEARTING_RECEIPT_V1 "), 3)
        self.assertTrue(all(record["delivery_id"] in body for record in [*quiet, failed]))

    def test_a_quiet_notice_to_the_session_that_started_the_run_is_still_sent(self):
        # The launching session may be waiting for exactly this end; only a supervisor's wait.
        record, = self.notices(sid="B", label="check", subject="compute run, quiet")
        with self.courier("claude", "B", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, self.duties("B"))
        self.assertEqual(len(sent), 1)
        self.assertIn("Routine, nothing to do (1 run): 1 ended normally (1 short or without metrics)",
                      sent[0]["text"])
        self.assertIn(record["delivery_id"], sent[0]["text"])

    def test_first_eight_then_four_and_other_recipient_progress(self):
        self.notices(sid="A", count=12)
        self.notices(sid="Z")
        selection, counts = {}, []
        for sid in ("A", "Z", "A"):
            with self.courier("claude", sid, receive=True) as sent:
                peer_steward._reconcile_obligations(self.store, self.duties(),
                    notice_selection=selection, runner_incarnation="canonical-test")
            self.assertEqual(len(sent), 1)
            counts.append(sent[0]["text"].count("HEARTING_RECEIPT_V1 "))
        self.assertEqual(counts, [8, 1, 4])
        self.assertTrue(all(duty["state"] == "complete" for duty in self.duties()))

    def test_each_canonical_member_rechecks_owner_identity_lease_and_fence(self):
        import dispatch_pending_delivery as pending
        for harness in ("claude", "codex"):
            for count in (1, 4, 8):
                for index in range(count):
                    for mutation in ("owner", "identity", "lease", "fence", "float-lease", "boolean-lease"):
                        with self.subTest(harness=harness, count=count, index=index, mutation=mutation):
                            sid = f"canonical-{harness}-{count}-{index}-{mutation}"
                            ref, recipient, records, duties = self.transfer(harness, sid, count)
                            original = records[index]
                            did = original["delivery_id"]
                            def change():
                                if mutation == "owner":
                                    pending.release_claim(self.root, sid, did, claim_owner=original["claim_owner"])
                                    pending.claim(self.root, sid, did, claim_owner="foreign-owner", lease_seconds=30,
                                        jobs=self.jobs, retry_context="foreign")
                                elif mutation == "fence":
                                    pending.prepare_submission_fence(self.root, sid, did,
                                        claim_owner=original["claim_owner"],
                                        expected_identity=pending.submission_fence_identity(original, sid))
                                else:
                                    path = pending.record_path(self.root, sid, did)
                                    raw = json.loads(path.read_text())
                                    raw.update({"session_generation": "replacement"} if mutation == "identity" else
                                        {"claim_deadline_ns": float(time.monotonic_ns() + 30_000_000_000)} if mutation == "float-lease" else
                                        {"claim_deadline_ns": True} if mutation == "boolean-lease" else
                                        {"claim_deadline_ns": time.monotonic_ns() - 1})
                                    path.write_text(json.dumps(raw))
                            with mock.patch.object(pending, "renew_unsubmitted_claim", return_value=original) if mutation == "lease" else contextlib.nullcontext():
                                self.assertEqual(self._native_first_write(ref, recipient, before=change), [])

    def test_queued_notice_context_never_grants_another_first_write(self):
        peer = peer_steward.peer_message
        for old_schema in (False, True):
            for state, reason in (("queued", "hook-context-emitted"), ("queued", "native-queue-accepted"),
                                  ("unverified", "native-inflight")):
                with self.subTest(old_schema=old_schema, state=state, reason=reason):
                    ref, recipient, records, duties = self.transfer(sid="queued-" + str(old_schema) + reason,
                        old_schema=old_schema)
                    row = peer._read_pending(ref)
                    peer._save_pending(dict(row, state=state, receipt=reason))
                    reservation = peer.reserve_pending_herdr(ref, recipient, receipt="hook-context-inflight",
                        allow_hook_context_recovery=True)
                    if reservation is not None:
                        self.assertIsNone(peer.begin_pending_write(reservation, recipient=recipient,
                            receipt="hook-context-inflight"))
                    self.assertFalse(obligations.registered_submission_current(peer._read_pending(ref)))

    def test_retained_single_notice_schema_uses_the_same_first_write_guard(self):
        import dispatch_pending_delivery as pending
        for harness in ("claude", "codex"):
            for mutation in ("none", "owner", "identity", "fence"):
                with self.subTest(harness=harness, mutation=mutation):
                    sid = "single-" + harness + mutation
                    ref, recipient, records, duties = self.transfer(harness, sid, old_schema=True)
                    original, = records
                    def change():
                        path = pending.record_path(self.root, sid, original["delivery_id"])
                        if mutation == "owner":
                            pending.release_claim(self.root, sid, original["delivery_id"], claim_owner=original["claim_owner"])
                            pending.claim(self.root, sid, original["delivery_id"], claim_owner="other-owner", lease_seconds=30,
                                          jobs=self.jobs, retry_context="other")
                        elif mutation == "identity":
                            raw = json.loads(path.read_text()); raw["session_generation"] = "replacement"
                            path.write_text(json.dumps(raw))
                        elif mutation == "fence":
                            pending.prepare_submission_fence(self.root, sid, original["delivery_id"],
                                claim_owner=original["claim_owner"], expected_identity=pending.submission_fence_identity(original, sid))
                    self.assertEqual(len(self._native_first_write(ref, recipient, before=change)), int(mutation == "none"))

    def test_original_receipt_survives_handover_unknown_graph_and_ack_retry(self):
        import dispatch_pending_delivery as pending
        import session_tidy
        peer = peer_steward.peer_message
        for old_schema in (False, True):
            for referenced in (False, True):
                with self.subTest(old_schema=old_schema, referenced=referenced):
                    sid = "receipt-" + str(old_schema) + str(referenced)
                    ref, recipient, records, duties = self.transfer(sid=sid,
                        count=1 if old_schema else 4, old_schema=old_schema, referenced=referenced)
                    wire = peer._read_pending(ref)["text"]
                    seal = peer._transfer_path(ref).read_bytes()
                    self.edge("claude", sid, sid + "-next")
                    bad = session_tidy.state_root() / "sessions" / (sid + "-unknown.jsonl")
                    bad.parent.mkdir(parents=True, exist_ok=True); bad.write_text("{bad}\n")
                    for record in records:
                        path = pending.record_path(self.root, sid, record["delivery_id"])
                        raw = json.loads(path.read_text()); raw.update(claim_owner="new-owner", claim_deadline_ns=1)
                        path.write_text(json.dumps(raw))
                    with mock.patch.object(pending, "ack_received", side_effect=OSError("ACK unavailable")):
                        self.assertEqual(peer.receive_peer_message(wire, recipient), 0)
                    received = peer._read_pending(ref)
                    self.assertEqual(received["text"], wire)
                    self.assertTrue(all(pending.read(self.root, sid, record["delivery_id"])["state"] == "claimed"
                                        for record in records))
                    with mock.patch.object(peer, "prepare_peer_message", side_effect=AssertionError("replay")), \
                         mock.patch.object(obligations, "_ordinary_notice_target", side_effect=AssertionError("historical ACK needs no current graph")):
                        self.assertTrue(peer._ack_registered_delivery(received))
                    self.assertTrue(all(pending.read(self.root, sid, record["delivery_id"])["state"] == "acked"
                                        for record in records))
                    self.assertEqual(peer._transfer_path(ref).read_bytes(), seal)
                    bad.unlink()  # This test's private malformed ledger only.

    def test_retained_single_notice_receipt_preserves_concurrent_terminal_duty(self):
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        for terminal in ("complete", "cancelled"):
            with self.subTest(terminal=terminal):
                sid = "single-terminal-" + terminal
                ref, recipient, records, duties = self.transfer(sid=sid, old_schema=True)
                duty, = duties
                cls = obligations.ObligationStore
                original_lock = cls._lock
                snapshots = []
                active = False
                def lock(store, duty_id):
                    nonlocal active
                    if duty_id == duty["id"] and not snapshots and not active:
                        active = True
                        try:
                            other = cls(self.root)
                            terminal_duty = other.update(duty_id, state=terminal,
                                delivery="already-settled", cleanup="complete",
                                observation={"phase": "settled", "transfer_ref": "f" * 32,
                                             "checkpoint": "concurrent"})
                            path = other._record_path(duty_id)
                            snapshots.append((terminal_duty, path.read_bytes(), path.stat().st_mtime_ns))
                        finally:
                            active = False
                    return original_lock(store, duty_id)
                with mock.patch.object(cls, "_lock", lock):
                    self.assertEqual(peer.receive_peer_message(peer._read_pending(ref)["text"], recipient), 0)
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(self.store.get(duty["id"]), snapshots[0][0])
                path = self.store._record_path(duty["id"])
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), snapshots[0][1:])
                self.assertEqual(pending.read(self.root, sid, records[0]["delivery_id"])["state"], "acked")

    def test_same_digest_replacement_is_not_adopted_at_group_or_single_receipt(self):
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        for old_schema in (False, True):
            for referenced in (False, True):
                with self.subTest(old_schema=old_schema, referenced=referenced):
                    sid = "replacement-" + str(old_schema) + str(referenced)
                    ref, recipient, records, duties = self.transfer(sid=sid,
                        count=1 if old_schema else 4, old_schema=old_schema, referenced=referenced)
                    original = records[0]
                    path = pending.record_path(self.root, sid, original["delivery_id"])
                    raw = json.loads(path.read_text()); raw["session_generation"] = "replacement"
                    path.write_text(json.dumps(raw))
                    self.assertEqual(peer.receive_peer_message(peer._read_pending(ref)["text"], recipient), 0)
                    replacement = pending.read(self.root, sid, original["delivery_id"])
                    self.assertEqual(replacement["receipt_digest"], original["receipt_digest"])
                    self.assertNotEqual(replacement["state"], "acked")
                    self.assertTrue(all(pending.read(self.root, sid, record["delivery_id"])["state"] == "acked"
                                        for record in records[1:]))

    def test_exact_pending_renewal_keeps_original_owner_identity_and_count(self):
        import dispatch_pending_delivery as pending
        for old_schema in (False, True):
            for harness in ("claude", "codex"):
                sid = "renew-" + harness + str(old_schema)
                ref, recipient, records, duties = self.transfer(harness, sid, old_schema=old_schema)
                record, = records
                path = pending.record_path(self.root, sid, record["delivery_id"])
                raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                path.write_text(json.dumps(raw))
                with mock.patch.object(pending, "renew_unsubmitted_claim", wraps=pending.renew_unsubmitted_claim) as renewal:
                    self.assertEqual(len(self._native_first_write(ref, recipient)), 1)
                self.assertEqual(renewal.call_count, 1)
                current = pending.read(self.root, sid, record["delivery_id"])
                self.assertGreater(current["claim_deadline_ns"], time.monotonic_ns())
                self.assertEqual(current["claim_owner"], record["claim_owner"])
                self.assertEqual(current["attempts"], record["attempts"])
                self.assertEqual(pending.received_ack_identity(current, sid, record["delivery_id"]),
                                 pending.received_ack_identity(record, sid, record["delivery_id"]))

    def test_explicit_binding_pair_precedes_tidy_and_depth_one_has_no_twelve_limit(self):
        import dispatch_seat_handover as handover
        import session_tidy
        self.edge("claude", "A", "tidy-B")
        for index in range(14):
            meta = self.parent_row("A", index=index)
            record, = self.notices(sid="A", label="authority-" + str(index), lineage={
                "kind": "attempt-parent", "harness": "claude", "session_id": "A", "attempt_id": meta["attempt_id"]})
            if index == 13:
                session_tidy._append_ledger_entry(session_tidy.Seat("pane", "canonical-explicit"),
                    {"event": "handover", "source": "retire", "harness": "codex", "sid": "A",
                     "from": {"harness": "claude", "sid": "A"}, "ts": 1,
                     "bindings": [handover.binding_of(self.jobs, meta)]})
                self.edge("codex", "A", "codex-C")
            expected = ("codex", "codex-C") if index == 13 else ("claude", "tidy-B")
            duty = next(d for d in self.duties("A") if d["intent"]["delivery_id"] == record["delivery_id"])
            self.assertEqual(handover.record_recipient_binding(record, "A", harness="claude", jobs=self.jobs), expected)
            self.assertEqual(obligations._ordinary_notice_target(duty["intent"]["identity"],
                duty["intent"]["carrier"]), (*expected, "A"))
        with self.courier("codex", "codex-C", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, [duty])
        self.assertEqual(len(sent), 1)

    def test_unknown_unchanged_duty_rechecks_new_lineage_before_backoff(self):
        record, = self.notices()
        duty, = self.duties()
        duty = self.store.update(duty["id"], state="unknown", observation={"reason": "recipient-lineage-unavailable"})
        retry = {duty["id"]: (peer_steward._obligation_retry_fingerprint(duty), time.monotonic() + 60, 1)}
        self.edge("claude", "canonical-A", "new-current")
        with self.courier("claude", "new-current", receive=True) as sent:
            peer_steward._reconcile_obligations(self.store, [duty], retry_state=retry)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.store.get(duty["id"])["state"], "complete")
        self.assertNotIn(duty["id"], retry)
        self.assertIn(record["delivery_id"], sent[0]["text"])

    def test_later_native_observation_rechecks_the_whole_canonical_body(self):
        import dispatch_pending_delivery as pending
        records = self.notices(count=4)
        import session_shell
        edged = []
        def observe(harness, sid):
            # The native observation made after every member is claimed is the
            # last one before submission; a successor appearing there must stop
            # the whole canonical body.
            if not edged and all(pending.read(self.root, "canonical-A", record["delivery_id"])["state"]
                                 == "claimed" for record in records):
                edged.append(True)
                self.edge("claude", "canonical-A", "late-successor")
            return None, "attachment-not-found"
        with self.courier("claude", "canonical-A") as sent, \
             mock.patch.object(session_shell, "exact_binding", side_effect=observe):
            peer_steward._reconcile_obligations(self.store, self.duties())
        self.assertEqual(edged, [True])
        self.assertEqual(sent, [])
        self.assertTrue(all(pending.read(self.root, "canonical-A", record["delivery_id"])["state"] == "pending"
                            for record in records))

    def test_writer_retry_uses_original_stored_lineage_and_one_logical_duty(self):
        import session_notice
        first = self.parent_row("A", index=0)
        second = self.parent_row("A", index=1)
        original = {"kind": "attempt-parent", "harness": "claude", "session_id": "A", "attempt_id": first["attempt_id"]}
        record, = self.notices(sid="A", lineage=original)
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
            session_notice.notify("claude", "A", key=record["receipt"]["key"], subject=record["receipt"]["subject"],
                text=record["receipt"]["text"], jobs=self.jobs,
                lineage={**original, "attempt_id": second["attempt_id"]})
        duty, = self.duties("A")
        self.assertEqual(duty["intent"]["identity"]["lineage"], original)
        self.assertEqual(duty["intent"]["delivery_id"], record["delivery_id"])

    def test_unknown_early_member_keeps_every_other_exact_original_receipt(self):
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        ref, recipient, records, duties = self.transfer(count=4)
        path = pending.record_path(self.root, recipient["session_id"], records[0]["delivery_id"])
        raw = json.loads(path.read_text()); raw["lineage"] = ["unknown-authority"]
        path.write_text(json.dumps(raw))
        self.assertEqual(peer.receive_peer_message(peer._read_pending(ref)["text"], recipient), 0)
        self.assertNotEqual(pending.read(self.root, recipient["session_id"], records[0]["delivery_id"])["state"], "acked")
        self.assertTrue(all(pending.read(self.root, recipient["session_id"], record["delivery_id"])["state"] == "acked"
                            for record in records[1:]))

    def _end_attempt(self, meta, status):
        """Close the one registry row of this fixture attempt as `status` (a worker that ended)."""
        lines = self.jobs.read_text().splitlines()
        self.jobs.write_text("\n".join(
            line.replace("\topen\t", "\t" + status + "\t", 1) if "attempt_id=" + meta["attempt_id"] + "," in line
            else line for line in lines) + "\n")

    def test_the_parent_of_an_attempt_is_found_however_the_attempt_ended_its_own_session_is_not(self):
        import dispatch_completion_join as join
        from dispatch_contract import dispatch_state_root
        from dispatch_seat_handover import record_recipient_binding, resolve_recipient
        for index, status in enumerate(("open", "running", "done", "killed", "cancelled", "failed", "unknown")):
            with self.subTest(status=status):
                sid = "ended-" + status
                meta = self.parent_row(sid, index=40 + index)
                state = dispatch_state_root(self.jobs) / "supervisor-state" / (meta["attempt_id"] + ".json")
                join._write_supervisor_state_unlocked(state, meta["attempt_id"], set(),
                    resource={"session_id": sid, "delivered": [], "outbox": None})
                self._end_attempt(meta, status)
                parent, = self.notices(sid=sid, label="parent-" + status, lineage={
                    "kind": "attempt-parent", "harness": "claude", "session_id": sid, "attempt_id": meta["attempt_id"]})
                owner, = self.notices(sid=sid, label="owner-" + status, lineage={
                    "kind": "owner-session", "harness": "claude", "session_id": sid, "attempt_id": meta["attempt_id"]})
                # the parent is a fact of the launch; a confirmed hand-over of that seat is still followed
                self.assertEqual(record_recipient_binding(parent, sid, harness="claude", jobs=self.jobs),
                                 ("claude", sid))
                self.edge("claude", sid, "next-" + status)
                self.assertEqual(record_recipient_binding(parent, sid, harness="claude", jobs=self.jobs),
                                 ("claude", "next-" + status))
                # the attempt's own session has nobody to read it once the attempt ended
                self.assertEqual(record_recipient_binding(owner, sid, harness="claude", jobs=self.jobs),
                                 ("claude", sid) if status in {"open", "running", "done"} else None)
        # no row at all: nothing to resolve, as before
        for question in ("attempt-parent", "owner-session"):
            answer = resolve_recipient(question, metadata={"session_id": "gone", "harness": "claude",
                "attempt_id": "att-never-registered"}, jobs=self.jobs, session="gone", harness="claude")
            self.assertEqual((answer.state, answer.reason), ("unreadable", "handover-unreadable:notice-attempt-unavailable"))

    def test_an_ended_owners_notice_is_refused_not_re_resolved_to_its_parent(self):
        # The owner and its parent are different sessions. The producer gives the
        # parent its own copy, so an owner that cannot receive its copy gets
        # nothing re-resolved to the parent: the answer is a refusal.
        from dispatch_seat_handover import record_recipient_binding
        for index, status in enumerate(("killed", "cancelled", "failed", "done")):
            with self.subTest(status=status):
                parent_sid, owner_sid = "sup-" + status, "own-" + status
                meta = self.parent_row(parent_sid, index=60 + index)
                self._end_attempt(meta, status)
                parent, = self.notices(sid=parent_sid, label="parent-" + status, lineage={
                    "kind": "attempt-parent", "harness": "claude", "session_id": parent_sid,
                    "attempt_id": meta["attempt_id"]})
                owner, = self.notices(sid=owner_sid, label="owner-" + status, lineage={
                    "kind": "owner-session", "harness": "claude", "session_id": owner_sid,
                    "attempt_id": meta["attempt_id"]})
                self.assertEqual(record_recipient_binding(parent, parent_sid, harness="claude", jobs=self.jobs),
                                 ("claude", parent_sid))
                self.assertIsNone(record_recipient_binding(owner, owner_sid, harness="claude", jobs=self.jobs))

    def test_owner_session_keeps_exact_native_consumer_after_tidy(self):
        import dispatch_completion_join as join
        from dispatch_contract import dispatch_state_root
        from dispatch_seat_handover import record_recipient_binding
        meta = self.parent_row("registered-parent")
        state = dispatch_state_root(self.jobs) / "supervisor-state" / (meta["attempt_id"] + ".json")
        join._write_supervisor_state_unlocked(state, meta["attempt_id"], set(),
            resource={"session_id": "owner-A", "delivered": [], "outbox": None})
        record, = self.notices(sid="owner-A", lineage={"kind": "owner-session", "harness": "claude",
            "session_id": "owner-A", "attempt_id": meta["attempt_id"]})
        self.edge("claude", "owner-A", "owner-B")
        self.assertEqual(record_recipient_binding(record, "owner-A", harness="claude"), ("claude", "owner-A"))
        state.write_text("{")
        self.assertIsNone(record_recipient_binding(record, "owner-A", harness="claude"))

    def test_three_questions_share_one_pass_without_transferring_the_native_consumer(self):
        import dispatch_completion_join as join
        from dispatch_contract import dispatch_state_root
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        from peer_read_context import PeerReadContext
        meta = self.parent_row("three-A")
        state = dispatch_state_root(self.jobs) / "supervisor-state" / (meta["attempt_id"] + ".json")
        join._write_supervisor_state_unlocked(state, meta["attempt_id"], set(),
            resource={"session_id": "three-A", "delivered": [], "outbox": None})
        self.edge("claude", "three-A", "three-seat")
        # Schema-1 exact job authority deliberately does not create a seat edge.
        tidy._append_ledger_entry(tidy.Seat("pane", "three-job"), {
            "event": "handover", "harness": "codex", "sid": "three-job", "ts": 2,
            "from": {"harness": "claude", "sid": "three-A"},
            "bindings": [handover.binding_of(self.jobs, meta)]})
        records = []
        for index, kind in enumerate(("provenance", "attempt-parent", "owner-session")):
            lineage = {"kind": kind, "harness": "claude", "session_id": "three-A"}
            if kind != "provenance":
                lineage["attempt_id"] = meta["attempt_id"]
            record, = self.notices(sid="three-A", label=kind, offset=index, lineage=lineage)
            records.append(record)
        frozen = [dict(record) for record in records]
        context = PeerReadContext()
        self.assertEqual([handover.record_recipient_binding(record, "three-A", harness="claude",
            jobs=self.jobs, read_context=context) for record in records],
            [("claude", "three-seat"), ("codex", "three-job"), ("claude", "three-A")])
        job = handover.resolve_recipient("job-holder", metadata=meta, jobs=self.jobs, read_context=context)
        self.assertEqual((job.session_id, job.harness, job.registered_session),
                         ("three-job", "codex", "three-A"))
        self.assertTrue(handover.owns(meta, "three-job", self.jobs, read_context=context))
        self.assertFalse(handover.owns(meta, "three-seat", self.jobs, read_context=context))
        self.assertEqual(records, frozen)
        with mock.patch.object(handover, "_readable_lineage_signature", side_effect=OSError("fixture outage")):
            self.assertEqual([handover.record_recipient_binding(record, "three-A", harness="claude",
                jobs=self.jobs) for record in records], [None, None, ("claude", "three-A")])
        state.write_text("{")
        self.assertIsNone(handover.record_recipient_binding(records[2], "three-A", harness="claude", jobs=self.jobs))

    def test_missing_contradictory_manual_and_fork_authority_stays_unresolved(self):
        import dispatch_seat_handover as handover
        import session_notice
        record, = self.notices()
        self.assertIsNone(handover.record_recipient_binding({**record, "lineage": []}, "canonical-A", harness="claude"))
        wrong = session_notice._stored_lineage(self.jobs, {"kind": "provenance", "harness": "codex", "session_id": "canonical-A"})
        self.assertIsNone(handover.record_recipient_binding({**record, "lineage": [wrong]}, "canonical-A", harness="claude"))
        for binding in (None, [], {"kind": "unknown", "harness": "claude", "session_id": "canonical-A"}):
            stored = session_notice.LINEAGE_PREFIX + json.dumps({"jobs": str(self.jobs), "binding": binding})
            self.assertIsNone(handover.record_recipient_binding({**record, "lineage": [stored]}, "canonical-A", harness="claude"))
        self.edge("claude", "canonical-A", "manual-B", source="manual-clear")
        self.assertEqual(handover.record_recipient_binding(record, "canonical-A", harness="claude"), ("claude", "canonical-A"))
        self.edge("claude", "canonical-A", "B")
        self.edge("claude", "canonical-A", "C")
        self.assertIsNone(handover.record_recipient_binding(record, "canonical-A", harness="claude"))



    def test_canonical_route_free_runner_releases_only_original_unsubmitted_group_claims(self):
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep
        import session_notice
        from types import SimpleNamespace
        for index in range(4):
            for mutation in ("identity", "owner", "fence", "lease", "terminal"):
                with self.subTest(index=index, mutation=mutation):
                    sid = f"runner-{index}-{mutation}"
                    with mock.patch.object(obligations, "ensure_normal_runner", return_value=False):
                        records = [session_notice.notify("claude", sid, key=f"runner:{sid}:{n}",
                                   subject="done", text="completed", jobs=self.jobs) for n in range(4)]
                    duties = [duty for duty in self.duties()
                              if duty["intent"]["identity"]["storage_recipient"] == sid]
                    changed = records[index]["delivery_id"]
                    captured = {}
                    real_render = sweep.delivery_context
                    def render(groups):
                        record = pending.read(self.root, sid, changed)
                        if mutation == "owner":
                            pending.release_claim(self.root, sid, changed, claim_owner=record["claim_owner"])
                            pending.claim(self.root, sid, changed, claim_owner="other-carrier", lease_seconds=30,
                                          jobs=self.jobs, retry_context="new-owner")
                        elif mutation == "terminal":
                            pending.ack_received(self.root, sid, changed,
                                expected_identity=pending.received_ack_identity(record, sid, changed),
                                acked_by="already-exact")
                        elif mutation == "fence":
                            pending.prepare_submission_fence(self.root, sid, changed,
                                claim_owner=record["claim_owner"],
                                expected_identity=pending.submission_fence_identity(record, sid))
                        else:
                            path = pending.record_path(self.root, sid, changed)
                            raw = json.loads(path.read_text())
                            raw.update({"route_node": "replacement-node"} if mutation == "identity" else
                                       {"claim_deadline_ns": time.monotonic_ns() - 1})
                            path.write_text(json.dumps(raw))
                        path = pending.record_path(self.root, sid, changed)
                        captured["bytes"] = path.read_bytes()
                        return real_render(groups)
                    agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:pNotice",
                              "agent_session": {"value": sid}}]}}
                    with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                            returncode=0, stdout=json.dumps(agents))), \
                         mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", sid)), \
                         mock.patch.object(sweep, "delivery_context", side_effect=render), \
                         mock.patch.object(peer_steward, "cmd_prompt") as prompt:
                        peer_steward._resume_session_notice_obligations(duties, self.store)
                    prompt.assert_not_called()
                    self.assertEqual(pending.record_path(self.root, sid, changed).read_bytes(), captured["bytes"])
                    self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "pending"
                                        for r in records if r["delivery_id"] != changed))

    def test_canonical_prepared_notice_group_recovers_after_later_handover_without_mutating_old_transfer(self):
        import dispatch_pending_delivery as pending
        import session_tidy as tidy
        from types import SimpleNamespace
        peer = peer_steward.peer_message
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.root)
        ref, recipient, records, duties = self.transfer("claude", "canonical-retarget", 4)
        sid, successor = recipient["session_id"], "retargeted-current-holder"
        seal = peer._transfer_path(ref).read_bytes()
        for record, duty in zip(records, duties):
            pending.mark_sent_ambiguous(self.root, sid, record["delivery_id"], claim_owner=record["claim_owner"])
            self.store.update(duty["id"], observation={**self.store.get(duty["id"])["observation"], "transfer_ref": ref})
        tidy._append_ledger_entry(tidy.Seat("pane", "prepared-retarget"),
            dict(event="succession", source="tidy-clear", harness="claude", sid=successor,
                 **{"from": {"harness": "claude", "sid": sid}}, ts=1))
        for record in records:
            path = pending.record_path(self.root, sid, record["delivery_id"])
            raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
            path.write_text(json.dumps(raw))
        sent = []
        def courier(args, *, expected_recipient, on_prepared, producer_binding):
            self.assertEqual(expected_recipient, ("claude", successor))
            wire, new_ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                {"harness": "claude", "session_id": successor}, defer=True,
                refs=args.ref, producer_binding=producer_binding)
            on_prepared(new_ref); sent.append(new_ref)
            self.assertEqual(peer.receive_peer_message(wire, {"harness": "claude", "session_id": successor}), 0)
            return 0
        agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:pRetarget",
                  "agent_session": {"value": successor}}]}}
        with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(agents))), \
             mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", successor)), \
             mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier):
            peer_steward._resume_session_notice_obligations(self.duties(), self.store)
        self.assertEqual(len(sent), 1)
        self.assertNotEqual(sent[0], ref)
        self.assertEqual(peer._transfer_path(ref).read_bytes(), seal)
        self.assertEqual(peer._read_pending(ref)["state"], "pending")
        self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "acked" for r in records))

    def test_canonical_prepared_retarget_holds_group_for_changed_owner_fence_identity_or_live_lease(self):
        import dispatch_pending_delivery as pending
        import session_tidy as tidy
        from types import SimpleNamespace
        peer = peer_steward.peer_message
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.root)
        for mutation in ("owner", "fence", "identity", "queued", "unverified", "live-lease"):
            with self.subTest(mutation=mutation):
                ref, recipient, records, duties = self.transfer("claude", "canonical-held-" + mutation, 4)
                sid, successor = recipient["session_id"], "current-" + mutation
                last = max(records, key=lambda value: value["delivery_id"])
                for record, duty in zip(records, duties):
                    if mutation == "fence" and record["delivery_id"] == last["delivery_id"]:
                        # Fence the add while live, then retain it after expiry.
                        pending.prepare_submission_fence(self.root, sid, last["delivery_id"],
                            claim_owner=last["claim_owner"],
                            expected_identity=pending.submission_fence_identity(last, sid))
                    pending.mark_sent_ambiguous(self.root, sid, record["delivery_id"], claim_owner=record["claim_owner"])
                    self.store.update(duty["id"], observation={**self.store.get(duty["id"])["observation"], "transfer_ref": ref})
                    path = pending.record_path(self.root, sid, record["delivery_id"])
                    raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                    path.write_text(json.dumps(raw))
                tidy._append_ledger_entry(tidy.Seat("pane", "held-" + mutation),
                    dict(event="succession", source="tidy-clear", harness="claude", sid=successor,
                         **{"from": {"harness": "claude", "sid": sid}}, ts=1))
                last = max(records, key=lambda value: value["delivery_id"])
                path = pending.record_path(self.root, sid, last["delivery_id"])
                if mutation in {"queued", "unverified"}:
                    peer._save_pending(dict(peer._read_pending(ref), state=mutation))
                elif mutation == "fence":
                    raw = json.loads(path.read_text()); raw["state"] = "claimed"
                    path.write_text(json.dumps(raw))
                else:
                    raw = json.loads(path.read_text())
                    raw.update({"claim_owner": "other-carrier"} if mutation == "owner" else
                               {"route_node": "replacement-node"} if mutation == "identity" else
                               {"claim_deadline_ns": time.monotonic_ns() + 30_000_000_000})
                    path.write_text(json.dumps(raw))
                protected = path.read_bytes()
                agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:pHeld",
                          "agent_session": {"value": successor}}]}}
                with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=json.dumps(agents))), \
                     mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", successor)), \
                     mock.patch.object(peer_steward, "cmd_prompt") as prompt:
                    peer_steward._resume_session_notice_obligations([self.store.get(d["id"]) for d in duties], self.store)
                prompt.assert_not_called()
                self.assertEqual(path.read_bytes(), protected)
                if mutation == "live-lease":
                    # Earlier claims returned safely to pending can recover normally too.
                    raw = json.loads(path.read_text()); raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                    path.write_text(json.dumps(raw))
                    sent = []
                    def courier(args, *, expected_recipient, on_prepared, producer_binding):
                        wire, new_ref = peer.prepare_peer_message(Path(args.body_file).read_text(),
                            {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                            {"harness": "claude", "session_id": successor}, defer=True,
                            refs=args.ref, producer_binding=producer_binding)
                        on_prepared(new_ref); sent.append(new_ref)
                        self.assertEqual(peer.receive_peer_message(wire, {"harness": "claude", "session_id": successor}), 0)
                        return 0
                    with mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                            returncode=0, stdout=json.dumps(agents))), \
                         mock.patch.object(peer_steward, "_resolve_target", return_value=("claude", successor)), \
                         mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier), \
                         mock.patch.object(pending.time, "time_ns", return_value=time.time_ns() + 1_000_000_000):
                        peer_steward._resume_session_notice_obligations([self.store.get(d["id"]) for d in duties], self.store)
                    self.assertEqual(len(sent), 1)
                    self.assertTrue(all(pending.read(self.root, sid, r["delivery_id"])["state"] == "acked" for r in records))


_LEASE_HOLDER = """\
import fcntl, os, time
mode = os.environ["CHILD_MODE"]
lease = os.open(os.environ["LEASE"], os.O_RDWR | os.O_CREAT, 0o600)
if mode == "hold":
    fcntl.flock(lease, fcntl.LOCK_EX)
elif mode == "dup":
    fcntl.flock(lease, fcntl.LOCK_EX)
    spare = os.dup(lease)
elif mode == "other":
    other = os.open(os.environ["OTHER"], os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(other, fcntl.LOCK_EX)
print("ready", flush=True)
time.sleep(60)
"""


class FirstGenerationObserverReplacementTest(unittest.TestCase):
    """Replacement of observers whose argv never advertised the lease fd."""

    RELATIVE = "utilities/codex-managed-completion.py"
    FIRST_GENERATION = ["--jobs", "J", "--sealed-batch-id", "batch-x", "--attempt-id", "att-x"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.data = self.base / "data"
        self.releases = self.data / "releases"
        self.releases.mkdir(parents=True)
        self.current_release = self._release("current")
        self.old_release = self._release("old")
        (self.data / "current").symlink_to(self.current_release)
        self.lease = self.base / "duty.lease"
        self.lease.write_text("", encoding="utf-8")
        self.other = self.base / "other.lease"
        self.argv = [value if value != "J" else str(self.base / "jobs.log")
                     for value in self.FIRST_GENERATION]
        self.children = []
        self.addCleanup(self._reap)

    def _release(self, name):
        root = self.releases / name
        for relative in ("core", "utilities", "tools/install"):
            (root / relative).mkdir(parents=True, exist_ok=True)
        (root / "RELEASE_VERSION").write_text(name + "\n", encoding="utf-8")
        (root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
        (root / "core/CORE.md").write_text("fixture\n", encoding="utf-8")
        for relative in ("utilities/peer_obligations.py", "utilities/peer-steward.py"):
            (root / relative).write_text("", encoding="utf-8")
        shutil.copy2(_HERE.parent / "tools/install/distribution.py",
                     root / "tools/install/distribution.py")
        (root / self.RELATIVE).write_text(_LEASE_HOLDER, encoding="utf-8")
        return root

    def _checkout(self, *, markers=True):
        root = self.base / "dev-checkout"
        (root / "utilities").mkdir(parents=True, exist_ok=True)
        (root / "core").mkdir(parents=True, exist_ok=True)
        if markers:
            (root / "utilities/peer_obligations.py").write_text("", encoding="utf-8")
            (root / "core/CORE.md").write_text("fixture\n", encoding="utf-8")
        (root / self.RELATIVE).write_text(_LEASE_HOLDER, encoding="utf-8")
        return root

    def _environment(self, mode, *, data=None, agent_home=None, fixture_home=None):
        environment = {
            "HOME": str(self.base / "home"),
            "HARNESS_DATA_ROOT": str(data or self.data),
            "AGENT_HOME": str(agent_home or self.current_release),
            "PATH": os.environ.get("PATH", ""),
            "CHILD_MODE": mode,
            "LEASE": str(self.lease),
            "OTHER": str(self.other),
        }
        if fixture_home is not None:
            # The shape of a development owner's test run: its own checkout
            # as AGENT_HOME and a throwaway HOME/XDG data root.
            del environment["HARNESS_DATA_ROOT"]
            environment["HOME"] = str(fixture_home)
            environment["XDG_DATA_HOME"] = str(fixture_home / ".local/share")
        return environment

    def _start(self, root, mode="hold", *, argv=None, data=None, agent_home=None,
               fixture_home=None):
        process = subprocess.Popen(
            [sys.executable, str(root / self.RELATIVE), *(argv or self.argv)],
            env=self._environment(mode, data=data, agent_home=agent_home,
                                  fixture_home=fixture_home),
            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
        self.children.append(process)
        self.assertEqual(process.stdout.readline().strip(), "ready")
        return process

    def _reap(self):
        for process in self.children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            process.stdout.close()

    def _replace(self, process, *, variants=None, replace_checkout=True):
        required = ["--jobs", self.argv[1], "--resume-obligation", "duty"]
        with mock.patch.object(obligations, "__file__",
                               str(self.current_release / "utilities/peer_obligations.py")), \
             mock.patch.dict(os.environ, self._environment("hold"), clear=True):
            binding = obligations.managed_service_binding(self.current_release)
            self.assertIsNotNone(binding)
            return obligations.replace_managed_observer(
                process.pid, obligations._proc_start_identity(process.pid), self.lease,
                self.RELATIVE, required, binding, lock_fd_option="--obligation-lock-fd",
                exact_arguments=True,
                argument_variants=[self.argv] if variants is None else variants,
                root=self.current_release, replace_checkout=replace_checkout)

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_lock_fd_is_found_from_proc_when_argv_does_not_advertise_it(self):
        process = self._start(self.old_release)
        self.assertEqual(self._replace(process), "replaced")
        process.wait(timeout=5)

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_unlisted_first_generation_arguments_are_not_replaced(self):
        process = self._start(self.old_release)
        self.assertFalse(self._replace(process, variants=[]))
        self.assertFalse(self._replace(process, variants=[[*self.argv, "--extra"]]))
        self.assertIsNone(process.poll())

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_no_lock_fd_proof_leaves_the_observer_alone(self):
        for mode in ("open", "other", "dup"):
            with self.subTest(mode=mode):
                process = self._start(self.old_release, mode)
                self.assertFalse(self._replace(process))
                self.assertIsNone(process.poll())

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_development_checkout_observer_is_legacy_and_replaced(self):
        process = self._start(self._checkout())
        self.assertEqual(self._replace(process), "replaced")
        process.wait(timeout=5)

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_development_checkout_with_its_own_home_is_replaced(self):
        checkout = self._checkout()
        process = self._start(checkout, agent_home=checkout,
                              fixture_home=self.base / "fixture-home")
        self.assertEqual(self._replace(process), "replaced")
        process.wait(timeout=5)

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_development_checkout_needs_markers_and_no_foreign_install(self):
        marker_less = self._start(self._checkout(markers=False))
        self.assertFalse(self._replace(marker_less))
        self.assertIsNone(marker_less.poll())
        marker_less.kill()
        marker_less.wait(timeout=5)
        foreign = self.base / "foreign-checkout"
        foreign.mkdir()
        elsewhere = self._start(self._checkout(), agent_home=foreign)
        self.assertFalse(self._replace(elsewhere))
        self.assertIsNone(elsewhere.poll())

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_development_checkout_is_left_alone_without_the_caller_opt_in(self):
        checkout = self._checkout()
        process = self._start(checkout, agent_home=checkout,
                              fixture_home=self.base / "fixture-home")
        self.assertFalse(self._replace(process, replace_checkout=False))
        self.assertIsNone(process.poll())

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_another_installs_release_is_not_a_checkout(self):
        foreign_data = self.base / "foreign-data"
        (foreign_data / "releases").mkdir(parents=True)
        foreign = foreign_data / "releases" / "foreign"
        shutil.copytree(self.old_release, foreign)
        process = self._start(foreign, agent_home=foreign,
                              fixture_home=self.base / "fixture-home")
        self.assertFalse(self._replace(process))
        self.assertIsNone(process.poll())

    @unittest.skipUnless(_PIDFD_HANDOFF, "pidfd handoff unavailable")
    def test_current_release_observer_is_still_reported_current(self):
        process = self._start(self.current_release)
        self.assertEqual(self._replace(process), "current")
        self.assertIsNone(process.poll())


class ReleaseSuccessorBindingTest(unittest.TestCase):
    """A process finds the installed release without any other process's help."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.data = self.base / "data"
        (self.data / "releases").mkdir(parents=True)
        self.old = self._release("old")
        self.new = self._release("new")
        self.pointer = self.data / "current"
        self.pointer.symlink_to(self.new)

    def _release(self, name):
        root = self.data / "releases" / name
        for relative in ("core", "utilities", "tools/install"):
            (root / relative).mkdir(parents=True, exist_ok=True)
        (root / "RELEASE_VERSION").write_text(name + "\n", encoding="utf-8")
        (root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
        (root / "core/CORE.md").write_text("fixture\n", encoding="utf-8")
        for relative in ("utilities/peer_obligations.py", "utilities/peer-steward.py"):
            (root / relative).write_text("", encoding="utf-8")
        shutil.copy2(_HERE.parent / "tools/install/distribution.py",
                     root / "tools/install/distribution.py")
        return root

    def _binding_from(self, root, *, agent_home=None, data=None):
        environment = {"HOME": str(self.base / "home"), "PATH": os.environ.get("PATH", ""),
                       "HARNESS_DATA_ROOT": str(data or self.data)}
        if agent_home is not False:
            environment["AGENT_HOME"] = str(agent_home or root)
        with mock.patch.object(obligations, "__file__", str(root / "utilities/peer_obligations.py")), \
             mock.patch.dict(os.environ, environment, clear=True):
            return obligations.release_successor_binding()

    def test_an_older_installed_release_is_given_the_pointer_to_move_by(self):
        self.assertEqual(self._binding_from(self.old), str(self.pointer))
        self.assertEqual(self._binding_from(self.old, agent_home=False), str(self.pointer))

    def test_a_helper_started_under_the_current_pointer_still_moves(self):
        # RV-1027#2: AGENT_HOME=<data>/current resolves to the new release after an
        # install, which made the helper read it as another install and stay put.
        self.assertEqual(self._binding_from(self.old, agent_home=self.pointer), str(self.pointer))
        # Another install's pointer is still not this install.
        other = self.base / "other-data"
        (other / "releases").mkdir(parents=True)
        (other / "current").symlink_to(self.new)
        self.assertIsNone(self._binding_from(self.old, agent_home=other / "current"))

    def test_the_installed_release_is_never_moved_again(self):
        self.assertIsNone(self._binding_from(self.new))

    def test_installed_release_reads_the_pointer_without_the_callers_environment(self):
        with mock.patch.dict(os.environ, {"HARNESS_DATA_ROOT": str(self.data),
                                          "AGENT_HOME": str(self.old)}):
            self.assertEqual(obligations.installed_release(self.old), self.new.resolve())
            self.assertEqual(obligations.active_service_root(str(self.pointer), root=self.old),
                             self.new.resolve())

    def test_checkouts_other_installs_mismatched_homes_and_broken_pointers_stay_put(self):
        checkout = self.base / "checkout"
        (checkout / "utilities").mkdir(parents=True)
        (checkout / "utilities/peer_obligations.py").write_text("", encoding="utf-8")
        self.assertIsNone(self._binding_from(checkout))
        foreign = self.base / "foreign-data"
        (foreign / "releases").mkdir(parents=True)
        self.assertIsNone(self._binding_from(self.old, data=foreign))
        # A home that names another release than the code is not this process's install.
        self.assertIsNone(self._binding_from(self.old, agent_home=self.new))
        self.pointer.unlink()
        self.pointer.symlink_to(self.data / "releases" / "missing")
        self.assertIsNone(self._binding_from(self.old))
        with mock.patch.dict(os.environ, {"HARNESS_DATA_ROOT": str(self.data)}):
            self.assertIsNone(obligations.installed_release(self.old))


if __name__ == "__main__":
    unittest.main()
