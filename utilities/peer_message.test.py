#!/usr/bin/env python3
"""Unit tests for utilities/peer-message.py (SD-122 peer-message ledger)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import contextlib
import errno
import fcntl
import io
import importlib.util
import itertools
import json
import os
import select
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import threading
from unittest import mock
from pathlib import Path
from split_module_fixture import patch_split, set_split

_HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("peer_message", str(_HERE / "peer-message.py"))
peer_message = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(peer_message)


class _TmpRootMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_root = Path(self._tmp.name)
        self.jobs_path = self.tmp_root / "jobs.log"
        self.jobs_path.touch()
        self._old_environ = dict(os.environ)
        for key in tuple(os.environ):
            if (key.startswith(("AGENT_DISPATCH_", "AGENT_ARTIFACT_", "AGENT_RUNTIME_",
                                "AGENT_SESSION_", "AGENT_THREAD_", "HERDR_"))
                    or key in {"AGENT_HOME", "CLAUDE_HOME", "AGENT_SERVICE_CURRENT",
                               "HEARTING_SERVICE_CURRENT", "SERVICE_CURRENT"}):
                os.environ.pop(key, None)
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs_path)
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.tmp_root / "peer-state")
        # C-9 makes `_iter_records` include dispatch and installed-runtime roots.
        # Isolate each root explicitly so list/status assertions cannot read live
        # peer records from this machine.
        os.environ["HOME"] = str(self.tmp_root / "home")
        os.environ["XDG_STATE_HOME"] = str(self.tmp_root / "xdg-state")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp_root / "xdg-config")
        os.environ["XDG_DATA_HOME"] = str(self.tmp_root / "xdg-data")
        os.environ["HARNESS_DATA_ROOT"] = str(self.tmp_root / "harness-data")
        os.environ["HARNESS_STATE_ROOT"] = str(self.tmp_root / "harness-state")
        os.environ["AGENT_RUNTIME_ROOT"] = str(self.tmp_root / "runtime")
        os.environ["AGENT_ARTIFACT_ROOT"] = str(self.tmp_root / "artifacts")
        os.environ["AGENT_ARTIFACT_OUTPUT_DIR"] = str(self.tmp_root / "artifacts" / "output")
        os.environ["CODEX_HOME"] = str(self.tmp_root / "home" / ".codex")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp_root / "home" / ".claude")
        os.environ["OPENCODE_CONFIG_DIR"] = str(self.tmp_root / "home" / ".config" / "opencode")
        os.environ.pop("AGENT_HOME", None)
        self.addCleanup(self._restore_environ)

    def _restore_environ(self):
        os.environ.clear()
        os.environ.update(self._old_environ)

    def _record(self, body="hello world\nsecond line", **overrides):
        args = dict(
            from_harness="claude", from_session_id="sid-a", from_project="proj",
            to_harness="claude", to_session_id="sid-b", to_name=None,
            kind="steer", surface="claude-native", status="sent", receipt=None,
            ref=[], body_file=None, body_stdin=True,
        )
        args.update(overrides)
        ns = peer_message.argparse.Namespace(**args)
        old_stdin = sys.stdin
        sys.stdin = _FakeStdin(body)
        try:
            return peer_message.cmd_record(ns)
        finally:
            sys.stdin = old_stdin

    def _ledger_file(self, from_sid="sid-a"):
        return peer_message._ledger_path(from_sid)


class _FakeStdin:
    def __init__(self, data):
        self._data = data

    def isatty(self):
        return False

    def read(self):
        return self._data


class PeerMessageTest(_TmpRootMixin, unittest.TestCase):
    def test_registered_completion_batch_of_24_fits_pending_transfer_limit(self):
        recipient = {"harness": "codex", "session_id": "batch-recipient"}
        sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        jobs = str(self.jobs_path.resolve())
        notices = []
        refs = []
        for index in range(24):
            suffix = f"{index:032x}"
            duty_id, attempt_id, delivery_id = (
                "registered-batch-" + suffix, "att-batch-" + suffix,
                "delivery-batch-" + suffix)
            refs.extend((duty_id, attempt_id, delivery_id))
            notices.append({"duty_id": duty_id, "attempt_id": attempt_id,
                "delivery_id": delivery_id, "storage_recipient": "batch-recipient",
                "receipt_digest": f"{index + 1:064x}",
                "claim_owner": "retained-rewake:" + duty_id})
        first = notices[0]
        producer = {"schema": peer_message._RUNTIME_PRODUCER_SCHEMA,
            "duty_id": first["duty_id"], "jobs": jobs,
            "attempt_id": first["attempt_id"], "carrier": "codex-native-queue",
            "delivery_id": first["delivery_id"], "receipt_digest": first["receipt_digest"],
            "recipient": recipient, "route_id": "rt-batch", "route_node": "execute",
            "dispatch_notices": notices}
        _text, ref = peer_message.prepare_peer_message(
            "[notice] 24 sibling completion receipts", sender, recipient,
            defer=True, refs=refs, producer_binding=producer)
        bindings = [{"duty_id": item["duty_id"], "jobs": jobs,
            "attempt_id": item["attempt_id"], "carrier": "codex-native-queue",
            "recipient_sid": recipient["session_id"],
            "storage_recipient": item["storage_recipient"],
            "delivery_id": item["delivery_id"], "claim_owner": item["claim_owner"],
            "receipt_digest": item["receipt_digest"]} for item in notices]
        peer_message.bind_dispatch_notice(ref, bindings)
        pending = peer_message._read_pending(ref)
        encoded = json.dumps(pending, ensure_ascii=False).encode("utf-8")
        self.assertEqual(len(pending["dispatch_notices"]), 24)
        self.assertLessEqual(len(encoded), 65536)
        altered = dict(pending["dispatch_notices"][0], duty_id="registered-batch-" + "f" * 32)
        peer_message._save_pending(dict(pending,
            dispatch_notices=[altered, *pending["dispatch_notices"][1:]]))
        with self.assertRaisesRegex(ValueError, "peer-dispatch-binding-invalid"):
            peer_message._read_pending(ref)

    def test_runtime_completion_uses_registered_binding_and_the_exact_receive_path(self):
        recipient = {"harness": "codex", "session_id": "runtime-recipient"}
        sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        duty_id = "registered-batch-" + "a" * 32
        attempt_id = "att-runtime-completion"
        delivery_id = "delivery-runtime-completion"
        refs = [duty_id, attempt_id, delivery_id]
        producer = {
            "schema": peer_message._RUNTIME_PRODUCER_SCHEMA,
            "duty_id": duty_id, "jobs": str(self.jobs_path),
            "attempt_id": attempt_id, "carrier": "codex-native-queue",
            "delivery_id": delivery_id, "receipt_digest": "b" * 64,
            "recipient": recipient, "route_id": "rt-runtime", "route_node": "execute",
        }
        body = "[notice] registered task completed"
        text, ref = peer_message.prepare_peer_message(
            body, sender, recipient, defer=True, refs=refs,
            producer_binding=producer, receipt="native-pending")
        replay = peer_message.prepare_peer_message(
            body, sender, recipient, defer=True, refs=refs,
            producer_binding=producer, receipt="native-pending")
        self.assertEqual(replay, (text, ref))
        self.assertIn("(runtime-from: runtime [?] Hearting runtime ; ref=" + ref + ")", text)
        transfer = peer_message._read_transfer_record(ref)
        pending = peer_message._read_pending(ref)
        self.assertEqual(transfer["from"], sender)
        self.assertEqual(transfer["producer_binding"], producer)
        self.assertEqual(pending["producer_binding"], producer)
        self.assertEqual(peer_message.parse_peer_trailer(
            text, recipient, include_ref=True)["source"], "runtime-completion")
        self.assertIsNone(peer_message.parse_peer_trailer(
            text, {"harness": "codex", "session_id": "another-recipient"}, include_ref=True
        ).get("transfer_ref"))
        self.assertIsNone(peer_message.prompt_origin(
            text.replace(body, body + " tampered"), "codex", recipient["session_id"]))
        self.assertEqual(peer_message.receive_peer_message(
            text, {"harness": "codex", "session_id": "another-recipient"}), 0)
        self.assertEqual(peer_message.receive_peer_message(
            text.replace(body, body + " tampered"), recipient), 1)
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        self.assertEqual(peer_message.receive_peer_message(text, recipient), 0)
        received = peer_message._read_pending(ref)
        self.assertEqual((received["state"], received["receipt"]), ("received", "exact-peer-ref"))
        self.assertEqual(received["producer_binding"], producer)
        origin = peer_message.prompt_origin(text, "codex", recipient["session_id"])
        self.assertEqual((origin["kind"], origin["transfer_ref"], origin["producer_binding"]),
                         ("runtime-completion", ref, producer))
        self.assertEqual(peer_message.receiver_guidance(text, recipient), "")
        notices = [row for row in peer_message._iter_records()
                   if row.get("transfer_ref") == ref and row.get("delivery", {}).get("status") == "received"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["from"]["harness"], "runtime")
        self.assertEqual(notices[0]["producer_binding"], producer)

    def test_runtime_completion_prompt_gets_no_memory_candidates(self):
        recipient = {"harness": "codex", "session_id": "runtime-recipient"}
        sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        duty_id = "registered-batch-" + "a" * 32
        refs = [duty_id, "att-runtime-completion", "delivery-runtime-completion"]
        producer = {
            "schema": peer_message._RUNTIME_PRODUCER_SCHEMA,
            "duty_id": duty_id, "jobs": str(self.jobs_path),
            "attempt_id": refs[1], "carrier": "codex-native-queue",
            "delivery_id": refs[2], "receipt_digest": "b" * 64,
            "recipient": recipient, "route_id": "rt-runtime", "route_node": "execute",
        }
        body = "[notice] zebrafish completion"
        text, _ref = peer_message.prepare_peer_message(
            body, sender, recipient, defer=True, refs=refs,
            producer_binding=producer, receipt="native-pending")
        root = Path(__file__).resolve().parents[1]
        store = self.tmp_root / "mem-store"
        store.mkdir()
        env = dict(os.environ, MEM_STORE=str(store), AGENT_HOME=str(root),
                   MEM_RECALL_EVENTS=str(self.tmp_root / "events.jsonl"),
                   MEM_RECALL_RECEIPTS=str(self.tmp_root / "receipts"))
        env.pop("AGENT_SESSION_ROLE", None)
        subprocess.run([sys.executable, str(root / "tools/memory/mem.py"), "add", "durable",
                        "decision", "zebrafish completion body", "--headline", "Zebrafish lead"],
                       cwd=str(self.tmp_root), env=env, check=True, capture_output=True)

        def candidates(prompt):
            return subprocess.run(
                ["bash", str(root / "hooks/mem-recall-inject.sh"), "--prompt", prompt,
                 "--cwd", str(self.tmp_root), "--session-id", recipient["session_id"],
                 "--runtime", "codex", "--format", "text"],
                cwd=str(root), env=env, text=True, capture_output=True, check=True).stdout

        self.assertIn("Zebrafish lead", candidates("zebrafish completion"))
        self.assertEqual(candidates(text), "")

    def test_runtime_sender_without_a_registered_producer_binding_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "runtime-producer-binding-required"):
            peer_message.prepare_peer_message(
                "runtime body", {"harness": "runtime", "session_id": None,
                                 "name": "Hearting runtime"},
                {"harness": "codex", "session_id": "recipient"}, defer=True)
        with self.assertRaisesRegex(ValueError, "runtime-producer-requires-receipt-envelope"):
            peer_message.prepare_peer_message(
                "runtime body", {"harness": "runtime", "session_id": None,
                                 "name": "Hearting runtime"},
                {"harness": "codex", "session_id": "recipient"}, defer=True,
                refs=["registered-batch-" + "a" * 32, "att-runtime", "delivery-runtime"],
                producer_binding={
                    "schema": peer_message._RUNTIME_PRODUCER_SCHEMA,
                    "duty_id": "registered-batch-" + "a" * 32, "jobs": str(self.jobs_path),
                    "attempt_id": "att-runtime", "carrier": "codex-native-queue",
                    "delivery_id": "delivery-runtime", "receipt_digest": "d" * 64,
                    "recipient": {"harness": "codex", "session_id": "recipient"},
                    "route_id": "rt", "route_node": "execute",
                }, with_trailer=False)

    def test_claude_native_prompt_origin_requires_a_whole_resolvable_envelope(self):
        envelope = ('<cross-session-message from="uds:/run/user/1000/peer.sock" '
                    'from-name="peer-a">exact peer request</cross-session-message>')
        with mock.patch.object(peer_message, "claude_session_id_for_address", return_value="claude-peer"):
            origin = peer_message.prompt_origin(envelope, "claude", "claude-recipient")
            mixed = peer_message.prompt_origin(envelope + "\nseparate user instruction",
                                               "claude", "claude-recipient")
        self.assertEqual((origin["kind"], origin["sender_harness"], origin["sender_session_id"]),
                         ("peer", "claude", "claude-peer"))
        self.assertIsNone(mixed)

    def test_runtime_completion_keeps_producer_binding_through_opencode_native_history(self):
        recipient = {"harness": "opencode", "session_id": "opencode-runtime-recipient"}
        sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        duty_id = "registered-batch-" + "f" * 32
        attempt_id, delivery_id = "att-opencode-runtime", "delivery-opencode-runtime"
        refs = [duty_id, attempt_id, delivery_id]
        producer = {
            "schema": peer_message._RUNTIME_PRODUCER_SCHEMA, "duty_id": duty_id,
            "jobs": str(self.jobs_path), "attempt_id": attempt_id,
            "carrier": "opencode-native", "delivery_id": delivery_id,
            "receipt_digest": "c" * 64, "recipient": recipient,
            "route_id": "rt-opencode", "route_node": "execute",
        }
        text, ref = peer_message.prepare_peer_message(
            "[notice] runtime completion", sender, recipient, defer=True,
            refs=refs, producer_binding=producer)
        native_id = "opencode-message-runtime"
        with peer_message.pending_lock(ref):
            row = peer_message._read_pending(ref)
            peer_message._save_pending(dict(row, state="queued", actual_message_id=native_id,
                                            receipt="native-queue-accepted"))
        args = peer_message.argparse.Namespace(
            to_harness="opencode", to_session_id=recipient["session_id"],
            received=ref, claim=None, queued=None, resuming=None, message_id=native_id)
        self.assertEqual(peer_message.cmd_pending(args), 0)
        received = peer_message._read_pending(ref)
        self.assertEqual((received["state"], received["receipt"], received["from"]),
                         ("received", "exact-native-history", sender))
        self.assertEqual(received["producer_binding"], producer)
        notice = next(row for row in peer_message._iter_records()
                      if row.get("transfer_ref") == ref)
        self.assertEqual(notice["producer_binding"], producer)
        self.assertEqual(notice["from"]["harness"], "runtime")

    def test_record_writes_exactly_one_line(self):
        rc = self._record()
        self.assertEqual(rc, 0)
        lines = self._ledger_file().read_text().splitlines()
        self.assertEqual(len(lines), 1)

    def test_generic_received_cmd_record_cannot_mint_exact_receiver_provenance(self):
        ref = "a" * 32
        self.assertEqual(self._record(kind="notice", status="received",
                                      receipt="exact-peer-ref", transfer_ref=ref), 0)
        record = json.loads(self._ledger_file().read_text().splitlines()[0])
        self.assertNotIn("receipt_provenance", record)
        self.assertNotIn("received_transfer_body_sha256", record)
        self.assertNotIn("receiver_binding", record)
        self.assertIsNone(peer_message._peer_notice_record(
            ref, {"harness": "claude", "session_id": "sid-b"}))

    def test_append_only(self):
        self._record()
        first = self._ledger_file().read_text().splitlines()[0]
        self._record()
        lines = self._ledger_file().read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], first)

    def test_schema_v1_fields(self):
        self._record()
        rec = json.loads(self._ledger_file().read_text().splitlines()[0])
        for key in ("schema_version", "message_id", "ts", "from", "to", "kind",
                    "summary", "body_sha256", "delivery", "refs"):
            self.assertIn(key, rec)
        self.assertEqual(rec["schema_version"], 1)
        self.assertEqual(len(rec["message_id"]), 16)
        int(rec["message_id"], 16)

    def test_same_second_repeated_records_get_distinct_message_ids(self):
        # Same sender/target/second-resolution ts/summary — the classic
        # steward-wait collision (its reproduction log left the repo with evidence/).
        to = {"session_id": "sid-b"}
        ts = "2026-09-02T00:00:00Z"
        id_a = peer_message._message_id("sid-a", to, ts, "same summary")
        id_b = peer_message._message_id("sid-a", to, ts, "same summary")
        self.assertNotEqual(id_a, id_b)
        for mid in (id_a, id_b):
            self.assertEqual(len(mid), 16)
            int(mid, 16)

    def test_summary_hard_truncated_at_200(self):
        body = "x" * 500
        self._record(body=body)
        rec = json.loads(self._ledger_file().read_text().splitlines()[0])
        self.assertEqual(len(rec["summary"]), 200)

    def test_body_text_absent_body_sha256_present(self):
        body = "first line only\nsuper-secret-body-text-marker\nline3"
        self._record(body=body)
        raw = self._ledger_file().read_text()
        self.assertNotIn("super-secret-body-text-marker", raw)
        rec = json.loads(raw.splitlines()[0])
        self.assertEqual(rec["body_sha256"], hashlib.sha256(body.encode()).hexdigest())

    def test_flock_serializes_concurrent_writers(self):
        import multiprocessing
        # Local targets need fork; Python 3.14 defaults to forkserver.
        multiprocessing = multiprocessing.get_context("fork")

        def worker(n):
            for i in range(20):
                self._record(body=f"worker {n} msg {i}")

        procs = [multiprocessing.Process(target=worker, args=(n,)) for n in range(2)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        lines = self._ledger_file().read_text().splitlines()
        self.assertEqual(len(lines), 40)
        for line in lines:
            json.loads(line)

    def test_list_skips_malformed_line(self):
        self._record(body="one")
        self._record(body="two")
        path = self._ledger_file()
        with open(path, "a") as fh:
            fh.write("{not json\n")
        ns = peer_message.argparse.Namespace(since_hours=None, limit=None)
        recs = list(peer_message._iter_records())
        self.assertEqual(len(recs), 2)

    def test_status_skips_malformed_line(self):
        self._record(body="one")
        path = self._ledger_file()
        with open(path, "a") as fh:
            fh.write("{also not json\n")
        ns = peer_message.argparse.Namespace(since_hours=None)
        rc = peer_message.cmd_status(ns)
        self.assertEqual(rc, 0)

    def test_unwritable_state_root_is_fail_soft(self):
        root = peer_message.peer_state_root() / "peer-messages"
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, stat.S_IREAD | stat.S_IEXEC)
        try:
            rc = self._record()
            self.assertNotEqual(rc, 0)
        finally:
            os.chmod(root, stat.S_IRWXU)

    def test_state_root_comes_from_resolver(self):
        self._record()
        path = self._ledger_file()
        self.assertTrue(str(path).startswith(str(self.tmp_root)))

    def test_exact_receiver_receipt_settles_the_matching_message_obligation(self):
        import peer_obligations

        sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "recipient-session", "name": "worker"}
        text, ref = peer_message.prepare_peer_message(
            "[steer] exact receipt", sender, recipient, defer=True)
        pending = peer_message._read_pending(ref)
        store = peer_obligations.ObligationStore()
        duty = store.create("message-" + ref, "message",
            {"server": "default", "pane": "", "harness": "codex",
             "session_id": "recipient-session"},
            {"ref": ref, "body_digest": pending["body_sha256"],
             "from": sender, "to": pending["to"]})

        self.assertEqual(peer_message.receive_peer_message(text, recipient), 0)
        transfer = peer_message._read_transfer_record(ref)
        notice = peer_message._peer_notice_record(ref, recipient)
        self.assertEqual(notice["receipt_provenance"],
                         "validated-peer-ref-receiver-v1")
        self.assertEqual(notice["received_transfer_body_sha256"], transfer["body_sha256"])
        self.assertEqual(notice["body_sha256"], hashlib.sha256(b"").hexdigest())
        self.assertNotEqual(notice["body_sha256"], notice["received_transfer_body_sha256"])
        settled = store.get(duty["id"])
        self.assertEqual((settled["state"], settled["result"], settled["delivery"]),
                         ("complete", "received", "acknowledged"))
        self.assertEqual(settled["observation"]["receiver_receipt"]["ref"], ref)
        self.assertEqual(settled["observation"]["receiver_receipt"]["recipient"]["session_id"],
                         "recipient-session")
        revision = settled["revision"]
        self.assertEqual(peer_message.receive_peer_message(text, recipient), 0)
        self.assertEqual(store.get(duty["id"])["revision"], revision)

    def test_late_exact_receipt_updates_cancelled_duty_when_pending_row_is_missing(self):
        import peer_obligations

        sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "recipient-session", "name": "worker"}
        text, ref = peer_message.prepare_peer_message(
            "[steer] late receipt after terminal delivery", sender, recipient, defer=True)
        pending = peer_message._read_pending(ref)
        store = peer_obligations.ObligationStore()
        identity = {"server": "default", "pane": "", "harness": "codex",
                    "session_id": "recipient-session"}
        duty = store.create("message-" + ref, "message", identity,
            {"ref": ref, "body_digest": pending["body_sha256"],
             "from": sender, "to": pending["to"]})
        evidence = {"kind": "recipient-session-absent", "server": "default",
                    "harness": "codex", "session_id": "recipient-session",
                    "census_complete": True, "session_absent": True,
                    "census_endpoint": "default"}
        self.assertEqual(peer_message.cancel_message_obligation(
            ref, duty_id=duty["id"], expected_revision=duty["revision"],
            identity=identity, message=pending, evidence=evidence), "cancelled")
        peer_message._pending_path(ref).unlink()

        self.assertEqual(peer_message.receive_peer_message(text, recipient), 0)
        latest = store.get(duty["id"])
        self.assertEqual((latest["state"], latest["result"], latest["delivery"]),
                         ("cancelled", None, "acknowledged"))
        self.assertEqual(latest["observation"]["receiver_receipt"]["ref"], ref)

    def test_an_ended_recipient_with_a_successor_is_refused_without_a_process_walk(self):
        import dispatch_seat_handover as handover
        import peer_obligations
        import peer_steward_native as native
        path = mock.patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "tools"), *sys.path])
        path.start()
        self.addCleanup(path.stop)
        from fleet.collectors import steward

        sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "ended-session", "name": "worker"}
        _text, ref = peer_message.prepare_peer_message(
            "[request] for a session that ended", sender, recipient, defer=True)
        pending = peer_message._read_pending(ref)
        store = peer_obligations.ObligationStore()
        identity = {"server": "default", "pane": "", "harness": "codex", "session_id": "ended-session"}
        duty = store.create("message-" + ref, "message", identity,
            {"ref": ref, "body_digest": pending["body_sha256"], "from": sender, "to": pending["to"]})
        evidence = {"kind": "recipient-session-ended", "server": "default", "harness": "codex",
                    "session_id": "ended-session", "lifetime": "ended",
                    "recipient_binding": peer_message.pending_delivery_binding(pending, include_acked=True)}
        # (lineage, end proof) -> (answer, whether the end proof is read)
        cases = (("successor", "ended", "changed", False),
                 ("ambiguous", "ended", "unknown", False),
                 ("self", "live", "unknown", True),
                 ("self", "unknown", "unknown", True),
                 ("self", "ended", "cancelled", True))
        for disposition, lifetime, answer, walked in cases:
            with self.subTest(lineage=disposition, lifetime=lifetime), \
                 mock.patch.object(handover, "lineage_graph", return_value={}), \
                 mock.patch.object(handover, "_chain_end", return_value=("next-session", disposition)), \
                 mock.patch.object(steward, "session_liveness", return_value="ended"), \
                 mock.patch.object(native, "native_lifetime", return_value=lifetime) as proof:
                self.assertEqual(peer_message.cancel_message_obligation(
                    ref, duty_id=duty["id"], expected_revision=duty["revision"],
                    identity=identity, message=pending, evidence=evidence), answer)
                self.assertEqual(proof.called, walked)
                self.assertEqual(store.get(duty["id"])["state"],
                                 "cancelled" if answer == "cancelled" else "pending")

    def test_path_layout(self):
        self._record()
        path = self._ledger_file()
        self.assertEqual(path.name, "sid-a.jsonl")
        self.assertRegex(path.parent.name, r"^\d{4}-\d{2}$")
        self.assertEqual(path.parent.parent.name, "peer-messages")


class PeerMessageEnumValidationTest(_TmpRootMixin, unittest.TestCase):
    def test_invalid_kind_rejected_no_record_typed_stderr(self):
        import io
        import contextlib

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = self._record(kind="not-a-kind")
        self.assertNotEqual(rc, 0)
        self.assertIn("peer-message: invalid-kind", stderr.getvalue())
        self.assertFalse(self._ledger_file().exists())

    def test_invalid_surface_rejected_no_record_typed_stderr(self):
        import io
        import contextlib

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = self._record(surface="unknown")
        self.assertNotEqual(rc, 0)
        self.assertIn("peer-message: invalid-surface", stderr.getvalue())
        self.assertFalse(self._ledger_file().exists())

    def test_invalid_status_rejected_no_record_typed_stderr(self):
        import io
        import contextlib

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = self._record(status="not-a-status")
        self.assertNotEqual(rc, 0)
        self.assertIn("peer-message: invalid-status", stderr.getvalue())
        self.assertFalse(self._ledger_file().exists())

    def test_valid_enum_values_all_pass(self):
        for kind in peer_message._KINDS:
            for surface in peer_message._SURFACES:
                for status in peer_message._STATUSES:
                    rc = self._record(kind=kind, surface=surface, status=status,
                                       from_session_id=f"sid-{kind}-{surface}-{status}")
                    self.assertEqual(rc, 0)

    def test_hook_call_site_values_are_in_enum(self):
        self.assertIn("claude-native", peer_message._SURFACES)
        self.assertIn("herdr", peer_message._SURFACES)
        self.assertIn("received", peer_message._STATUSES)
        self.assertIn("sent", peer_message._STATUSES)

    def test_surface_required_by_argparse(self):
        parser_argv = [
            "record",
            "--from-harness", "claude", "--from-session-id", "sid-a",
            "--to-harness", "claude", "--to-name", "peer-1",
        ]
        with self.assertRaises(SystemExit):
            peer_message.main(parser_argv)


class PeerMessageBodyFlagTest(_TmpRootMixin, unittest.TestCase):
    def test_no_body_flag_does_not_touch_stdin_and_returns_empty(self):
        class _RaisingStdin:
            def isatty(self):
                return False

            def read(self):
                raise AssertionError("stdin must not be read when no body flag is given")

        args = dict(
            from_harness="claude", from_session_id="sid-a", from_project="proj",
            to_harness="claude", to_session_id="sid-b", to_name=None,
            kind="steer", surface="claude-native", status="sent", receipt=None,
            ref=[], body_file=None, body_stdin=False,
        )
        ns = peer_message.argparse.Namespace(**args)
        old_stdin = sys.stdin
        sys.stdin = _RaisingStdin()
        try:
            rc = peer_message.cmd_record(ns)
        finally:
            sys.stdin = old_stdin
        self.assertEqual(rc, 0)
        rec = json.loads(self._ledger_file().read_text().splitlines()[0])
        self.assertEqual(rec["summary"], "")
        self.assertEqual(rec["body_sha256"], hashlib.sha256(b"").hexdigest())

    def test_body_stdin_flag_reads_stdin(self):
        args = dict(
            from_harness="claude", from_session_id="sid-a", from_project="proj",
            to_harness="claude", to_session_id="sid-b", to_name=None,
            kind="steer", surface="claude-native", status="sent", receipt=None,
            ref=[], body_file=None, body_stdin=True,
        )
        ns = peer_message.argparse.Namespace(**args)
        old_stdin = sys.stdin
        sys.stdin = _FakeStdin("piped body\nsecond")
        try:
            rc = peer_message.cmd_record(ns)
        finally:
            sys.stdin = old_stdin
        self.assertEqual(rc, 0)
        rec = json.loads(self._ledger_file().read_text().splitlines()[0])
        self.assertEqual(rec["summary"], "piped body")


def _rec(sid, to_sid, summary, ts="2026-09-01T00:00:00Z"):
    return {
        "schema_version": 1, "message_id": summary, "ts": ts,
        "from": {"harness": "claude", "session_id": sid, "project": "p"},
        "to": {"harness": "claude", "session_id": to_sid}, "kind": "steer",
        "summary": summary, "body_sha256": "x",
        "delivery": {"surface": "herdr", "status": "sent", "receipt": None}, "refs": [],
    }


class IterRecordsMultiRootTest(_TmpRootMixin, unittest.TestCase):
    """C-9 — `_iter_records` (the engine behind `list`/`status`) reads the SAME
    root set every other peer-ledger consumer reads (`steward_marker_roots`), not
    just the one root new writes land under. C-1 moves only where NEW records
    land; it never migrates history, so a record still sitting under the old
    dispatch-registry root must not silently disappear from `list`/`status`."""

    def _write_shard(self, root, sid, rec):
        month_dir = Path(root) / "peer-messages" / time.strftime("%Y-%m", time.gmtime())
        month_dir.mkdir(parents=True, exist_ok=True)
        with open(month_dir / ("%s.jsonl" % sid), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")

    def test_iter_records_reads_both_the_new_and_the_old_root(self):
        old_root = peer_message._ledger_root()      # AGENT_DISPATCH_JOBS-derived (pre-C-1 root)
        new_root = peer_message.peer_state_root()   # AGENT_PEER_LEDGER_ROOT (C-1 canonical root)
        self.assertNotEqual(str(old_root), str(new_root))
        self._write_shard(old_root, "sid-old", _rec("sid-old", "sid-x", "old-root"))
        self._write_shard(new_root, "sid-new", _rec("sid-new", "sid-y", "new-root"))

        recs = list(peer_message._iter_records())
        self.assertEqual({r["summary"] for r in recs}, {"old-root", "new-root"})

        # A root that appears twice in the resolver's list must not double its records.
        with mock.patch.object(peer_message, "steward_marker_roots",
                                return_value=([Path(new_root), Path(new_root)], "test")):
            recs_dup = list(peer_message._iter_records())
        self.assertEqual(len(recs_dup), 1)
        self.assertEqual(recs_dup[0]["summary"], "new-root")

        # cmd_list/cmd_status go through the same engine and see both records too.
        recs_by_cmd = list(peer_message._iter_records(since_hours=None))
        self.assertEqual(len(recs_by_cmd), 2)


class ReadTransferRecordCrossRootTest(_TmpRootMixin, unittest.TestCase):
    """C-4 — sender and receiver processes commonly run under different
    per-runtime `AGENT_DISPATCH_JOBS` (§2.2: a Codex managed session inherits its
    own dispatch tree). Before C-1, `_transfer_path` followed that same
    per-process value, so a sender and receiver with different
    `AGENT_DISPATCH_JOBS` wrote/read two different transfer-record roots. C-1
    anchors `_transfer_path` to `peer_state_root()` instead, which both
    processes resolve to the SAME value regardless of `AGENT_DISPATCH_JOBS` —
    this is what actually lets the receiver's `parse_peer_trailer` recover the
    sender's identity."""

    def test_transfer_record_written_under_one_dispatch_root_is_read_under_another(self):
        recipient = {"harness": "codex", "session_id": "recipient-a"}
        sender = {"harness": "codex", "session_id": "sender-a", "name": "s"}
        text, ref = peer_message.prepare_peer_message("body", sender, recipient)
        own_path = peer_message._transfer_path(ref)
        self.assertTrue(own_path.exists())
        # Simulate a receiving process with a different AGENT_DISPATCH_JOBS (its own
        # runtime's dispatch root) while AGENT_PEER_LEDGER_ROOT — the value that
        # actually governs `_transfer_path` since C-1 — stays the same.
        other_jobs = self.tmp_root / "other-runtime" / "jobs.log"
        other_jobs.parent.mkdir(parents=True)
        other_jobs.touch()
        os.environ["AGENT_DISPATCH_JOBS"] = str(other_jobs)
        self.assertEqual(peer_message._transfer_path(ref), own_path)
        parsed = peer_message.parse_peer_trailer(text, recipient)
        self.assertEqual(parsed["session_id"], sender["session_id"])


class F100cSenderAndStewardTest(unittest.TestCase):
    """F-100c — from.name, the herdr sender trailer, and the steward marker."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._old = dict(os.environ)
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.root / "jobs.log")
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.root)
        # See `_TmpRootMixin.setUp` — isolates every read candidate
        # `steward_marker_roots()`'s fleet-reader branch can add.
        os.environ["HOME"] = str(self.root / "home")
        os.environ.pop("XDG_STATE_HOME", None)
        os.environ.pop("HARNESS_STATE_ROOT", None)
        os.environ.pop("CODEX_HOME", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        (self.root / "jobs.log").touch()
        os.environ.pop("AGENT_HOME", None)
        self.addCleanup(self._restore)

    def _restore(self):
        os.environ.clear()
        os.environ.update(self._old)

    def _ns(self, **over):
        base = dict(from_harness="claude", from_session_id="sid-a", from_project="p",
                    from_name=None, to_harness="codex", to_session_id="sid-c", to_name="child",
                    kind="steer", surface="herdr", status="sent", receipt=None, ref=[],
                    body_file=None, body_stdin=False)
        base.update(over)
        return peer_message.argparse.Namespace(**base)

    def _records(self):
        out = []
        for f in (peer_message.peer_state_root() / "peer-messages").rglob("*.jsonl"):
            out += [json.loads(l) for l in f.read_text().splitlines() if l.strip()]
        return out

    def test_from_name_is_additive(self):
        self.assertEqual(peer_message.cmd_record(self._ns()), 0)
        self.assertEqual(peer_message.cmd_record(self._ns(from_name="hearting-46")), 0)
        recs = self._records()
        self.assertNotIn("name", recs[0]["from"])
        self.assertEqual(recs[1]["from"]["name"], "hearting-46")

    def test_trailer_round_trip_and_last_wins(self):
        t = peer_message.peer_trailer("claude", "sid-a", "hearting-46")
        self.assertIn("(peer-from: claude [?] hearting-46)", t)
        self.assertEqual(peer_message.parse_peer_trailer("body\n\n" + t),
                         {"harness": "claude", "session_id": None, "name": "hearting-46"})
        self.assertEqual(peer_message.parse_peer_trailer("(peer-from: codex 01a0)")["name"], None)
        two = "(peer-from: codex one)\nx\n(peer-from: claude two n)"
        self.assertEqual(peer_message.parse_peer_trailer(two)["session_id"], "two")
        self.assertIsNone(peer_message.parse_peer_trailer("no trailer here"))
        self.assertIsNone(peer_message.parse_peer_trailer(None))
        # a name with a ')' cannot break the envelope
        self.assertEqual(peer_message.parse_peer_trailer(
            peer_message.peer_trailer("claude", "s", "a) b"))["name"], "a  b".replace("  ", " "))

    def test_trailer_drops_a_derived_label_that_only_repeats_the_tag(self):
        # BC-SMALL-SURFACE-1112 #4: `claude [57] 2026-11-57` read as a date; SID and ref stay.
        # RV-PR1533-1112: only Fleet's `nameSource == "derived"` record drops a name; a
        # user-set `release-57` has the same shape and stays (the `derived_tag` contract).
        sessions = self.root / "cfg" / "sessions"
        sessions.mkdir(parents=True)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "cfg")

        def trailer(name, source):
            (sessions / "1.json").write_text(json.dumps(
                {"sessionId": "sid-a", "name": name, "nameSource": source}))
            with mock.patch.object(peer_message, "peer_alias", return_value="[57]"):
                return peer_message.peer_trailer("claude", "sid-a", name,
                                                 transfer_ref="a" * 32, pane_id="w1:p3")

        self.assertEqual(trailer("2026-11-57", "derived"),
                         "(peer-from: claude [57] ; ref=" + "a" * 32 + ")")
        self.assertIn("(peer-from: claude [57] release-notes ; ref=", trailer("release-notes", "user"))
        user_set = trailer("release-57", "user")
        self.assertIn("(peer-from: claude [57] release-57 ; ref=", user_set)
        self.assertEqual(peer_message.parse_peer_trailer(user_set)["name"], "release-57")
        # No registry record is no provenance: the name stays.
        (sessions / "1.json").unlink()
        with mock.patch.object(peer_message, "peer_alias", return_value="[57]"):
            self.assertIn("claude [57] 2026-11-57)",
                          peer_message.peer_trailer("claude", "sid-a", "2026-11-57", pane_id="w1:p3"))

    def _marker_keys_on_disk(self):
        return {(h, d.get("session_id")) for h, _p, d in
                peer_message._iter_marker_files(peer_message.peer_state_root()) if d}

    def test_record_never_marks_the_sender_whatever_the_kind(self):
        """Role ≠ communication (user 2026-09-06: every session that talked showed d=−1).
        A worker's `[handoff]` to its steward is a message; so is a SendMessage with
        `notify_when_idle`, which the Claude hook records as `kind=watch` (review #1)."""
        for kind in peer_message._KINDS:
            for status in ("sent", "delivered", "received"):
                self.assertEqual(peer_message.cmd_record(self._ns(kind=kind, status=status)), 0)
        self.assertEqual(peer_message.read_steward_markers(), {})
        self.assertEqual(self._marker_keys_on_disk(), set())
        self.assertFalse(peer_message.steward_marker_path("claude", "sid-a").exists())
        self.assertFalse((peer_message.peer_state_root() / "peer-steward").exists())

    def test_mark_steward_requires_an_evidence_source_and_release_clears(self):
        ts = "2026-09-06T00:00:00Z"
        to = {"harness": "codex", "session_id": "sid-c", "name": "child"}
        self.assertFalse(peer_message.mark_steward("claude", "sid-a", to, "handoff", ts))
        self.assertFalse(peer_message.mark_steward("claude", "sid-a", to, "watch", ts))       # no source
        self.assertFalse(peer_message.mark_steward("claude", "sid-a", to, "steer", ts, source="steer"))
        self.assertFalse(peer_message.mark_steward("claude", "", to, "watch", ts, source="watch"))
        self.assertFalse(peer_message.steward_marker_path("claude", "sid-a").exists())
        self.assertTrue(peer_message.mark_steward("claude", "sid-a", to, "start", ts, source="start"))
        self.assertTrue(peer_message.mark_steward("claude", "sid-a", to, "watch", ts, source="watch"))
        self.assertTrue(peer_message.mark_steward("claude", "sid-a",
                                                  {"harness": "unknown", "name": "-"},
                                                  "explicit", ts, source="explicit"))
        marker = peer_message.read_steward_markers()[("claude", "sid-a")]
        self.assertEqual({e["source"] for e in marker["targets"].values()}, {"watch", "explicit"})
        self.assertEqual(marker["targets"]["sid-c"]["harness"], "codex")
        self.assertEqual(marker["schema_version"], 2)
        self.assertEqual(peer_message.cmd_release(peer_message.argparse.Namespace(
            harness="claude", session_id="sid-a")), 0)
        self.assertEqual(peer_message.read_steward_markers(), {})

    def _closed_session_fixture(self, relations_by_call, watches=()):
        import dispatch_seat_handover as handover
        released = []

        def fake_release(seat, harness, sid, generation, relation=None):
            released.append((harness, sid, generation))
            return True

        calls = iter(relations_by_call)
        patches = [
            mock.patch.object(handover, "resolved_steward_relations",
                              side_effect=lambda *a, **k: next(calls)),
            mock.patch.object(handover, "record_steward_release", side_effect=fake_release),
            mock.patch.object(handover, "resolved_watch_references", return_value=list(watches)),
            mock.patch.object(peer_message, "_steward_check")]
        mocks = [patch.start() for patch in patches]
        for patch in patches:
            self.addCleanup(patch.stop)
        return released, mocks[3]

    @staticmethod
    def _role(holder, origin="sid-a", released=False):
        return {"generation": "g1", "seat_key": "k1", "released": released,
                "origin": {"harness": "claude", "sid": origin},
                "holder": {"harness": "claude", "sid": holder}}

    def test_release_closed_session_releases_the_roles_the_session_holds(self):
        ts = "2026-11-02T00:00:00Z"
        self.assertTrue(peer_message.mark_steward("claude", "sid-a", {"harness": "unknown", "name": "-"},
                                                  "explicit", ts, source="explicit"))
        root = str(peer_message.peer_state_root())
        # Calls: the choice, the re-read under the seat lock, the remaining-role check.
        released, check = self._closed_session_fixture(
            [[self._role("sid-a")], [self._role("sid-a")], []],
            watches=[{"watch_id": "w1", "storage_root": root},
                     {"watch_id": "w2", "storage_root": "/elsewhere"}])
        settle = mock.Mock(return_value=True)
        summary = peer_message.release_closed_session("claude", "sid-a", reason="retired",
                                                      settle_watch=settle)
        self.assertEqual(released, [("claude", "sid-a", "g1")])
        self.assertEqual(summary, {"roles": 1, "marker": "removed", "watches": 1, "skipped": 1})
        self.assertFalse(peer_message.steward_marker_path("claude", "sid-a").exists())
        settle.assert_called_once_with("w1")
        check.assert_called_once_with("settle_session", "claude", "sid-a", reason="retired")

    def test_release_closed_session_leaves_a_role_already_handed_to_a_successor(self):
        ts = "2026-11-02T00:00:00Z"
        self.assertTrue(peer_message.mark_steward("claude", "sid-a", {"harness": "unknown", "name": "-"},
                                                  "explicit", ts, source="explicit"))
        released, check = self._closed_session_fixture(
            [[self._role("sid-new")], [self._role("sid-new")]])
        summary = peer_message.release_closed_session("claude", "sid-a", reason="retired",
                                                      settle_watch=mock.Mock())
        self.assertEqual(released, [])
        self.assertEqual((summary["roles"], summary["marker"]), (0, "kept"))
        self.assertTrue(peer_message.steward_marker_path("claude", "sid-a").exists())
        check.assert_not_called()

    def test_release_closed_session_skips_a_role_handed_over_before_the_seat_lock(self):
        """The choice read outside the lock still names this session; under the lock the
        role already belongs to the successor, so nothing is written against it."""
        ts = "2026-11-02T00:00:00Z"
        self.assertTrue(peer_message.mark_steward("claude", "sid-a", {"harness": "unknown", "name": "-"},
                                                  "explicit", ts, source="explicit"))
        handed = dict(self._role("sid-new"), lineage=[{"from": "sid-a", "to": "sid-new"}])
        released, check = self._closed_session_fixture(
            [[self._role("sid-a")], [handed], [handed]])
        summary = peer_message.release_closed_session("claude", "sid-a", reason="cleared",
                                                      settle_watch=mock.Mock())
        self.assertEqual(released, [])
        self.assertEqual((summary["roles"], summary["marker"]), (0, "kept"))
        check.assert_not_called()

    def test_release_closed_session_reports_unresolved_roles_and_keeps_going(self):
        import dispatch_seat_handover as handover
        released, _check = self._closed_session_fixture([[self._role("sid-a")], [self._role("sid-a")]])
        with mock.patch.object(handover, "record_steward_release", return_value=False):
            watch = mock.Mock(return_value=True)
            summary = peer_message.release_closed_session("claude", "sid-a", reason="retired",
                                                          settle_watch=watch)
        self.assertEqual(summary["roles"], "unresolved")
        self.assertEqual(released, [])

    def test_schema_version_2_only_when_every_entry_carries_a_source(self):
        path = self._write_marker("claude", "sid-a", {
            "h": {"harness": "claude", "session_id": "h", "name": "h", "kind": "handoff", "ts": "1"}})
        to = {"harness": "codex", "session_id": "w", "name": "w"}
        self.assertTrue(peer_message.mark_steward("claude", "sid-a", to, "watch", "2", source="watch"))
        data = json.loads(path.read_text())
        self.assertEqual(data["schema_version"], 1)      # a source-less entry remains
        self.assertEqual({e.get("source") for e in data["targets"].values()}, {None, "watch"})
        self.assertTrue(peer_message.mark_steward("claude", "sid-b", to, "watch", "2", source="watch"))
        self.assertEqual(json.loads(peer_message.steward_marker_path("claude", "sid-b").read_text())
                         ["schema_version"], 2)

    def _anchored_start_marker(self):
        ts = "2026-09-06T00:00:00Z"
        path = peer_message.steward_marker_path("claude", "sid-a")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema_version": 2, "harness": "claude", "session_id": "sid-a",
            "since": ts, "updated": ts, "generation": "gen-1",
            "targets": {
                "started-name": {"harness": "codex", "session_id": None, "name": "started-name",
                                 "kind": "start", "source": "start", "pane": "w1:p1",
                                 "server": "default", "start_process": [4242, "1000"], "ts": ts},
                "other": {"harness": "claude", "session_id": "other", "name": "other",
                          "kind": "watch", "source": "watch", "ts": ts}}}))
        return path

    def test_complete_started_target_fills_only_the_exactly_anchored_entry(self):
        path = self._anchored_start_marker()
        before = path.read_bytes()
        anchor = [4242, "1000"]
        # A reused pid (same pid, another start tick) and another pid fill nothing.
        self.assertFalse(peer_message.complete_started_target(
            "claude", "sid-a", target_harness="codex", anchor=[4242, "9999"],
            target_session_id="sid-child"))
        self.assertFalse(peer_message.complete_started_target(
            "claude", "sid-a", target_harness="codex", anchor=[777, "1000"],
            target_session_id="sid-child"))
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(peer_message.complete_started_target(
            "claude", "sid-a", target_harness="codex", anchor=anchor,
            target_session_id="sid-child"))
        data = json.loads(path.read_text())
        self.assertEqual(data["generation"], "gen-1")
        self.assertEqual(set(data["targets"]), {"sid-child", "other"})
        entry = data["targets"]["sid-child"]
        self.assertEqual(entry["session_id"], "sid-child")
        self.assertEqual(entry["start_process"], anchor)
        self.assertEqual(entry["pane"], "w1:p1")
        self.assertEqual(entry["ts"], "2026-09-06T00:00:00Z")
        # Once filled, the same completion is a no-op: nothing is written again.
        filled = path.read_bytes()
        self.assertFalse(peer_message.complete_started_target(
            "claude", "sid-a", target_harness="codex", anchor=anchor,
            target_session_id="sid-child"))
        self.assertEqual(path.read_bytes(), filled)

    def test_complete_started_target_refuses_an_ambiguous_anchor(self):
        path = self._anchored_start_marker()
        data = json.loads(path.read_text())
        data["targets"]["second"] = {**data["targets"]["started-name"], "name": "second"}
        path.write_text(json.dumps(data))
        before = path.read_bytes()
        self.assertFalse(peer_message.complete_started_target(
            "claude", "sid-a", target_harness="codex", anchor=[4242, "1000"],
            target_session_id="sid-child"))
        self.assertEqual(path.read_bytes(), before)

    def _write_marker(self, harness, sid, targets, updated="2026-09-06T00:00:00Z"):
        path = peer_message.steward_marker_path(harness, sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema_version": 1, "harness": harness, "session_id": sid,
                                    "since": updated, "updated": updated, "targets": targets}))
        return path

    def test_marker_scan_does_not_open_runner_duty_records(self):
        target = {"self": {"harness": "unknown", "name": "-", "kind": "explicit", "source": "explicit"}}
        marker = self._write_marker("claude", "steward-1", target)
        runner_file = marker.parent.parent / "runner-duties" / "settled-owners.json"
        runner_file.parent.mkdir()
        runner_file.write_text("{}")
        with mock.patch.object(peer_message, "open", create=True, wraps=open) as reads:
            markers = peer_message.read_steward_markers([marker.parent.parent.parent])
        self.assertEqual(set(markers), {("claude", "steward-1")})
        self.assertNotIn(runner_file, [call.args[0] for call in reads.call_args_list])

    def test_legacy_markers_are_judged_by_kind_and_handoff_only_ones_are_ignored(self):
        """Markers the old rule left behind carry no `source`: a wait/watch entry (kind=watch)
        and the old `steward on` placeholder (kind=watch, name '-') still count; entries from
        steer/handoff/gate-relay sends do not — no migration, the reader just stops believing
        them."""
        self._write_marker("claude", "worker-1", {
            "w1:p15": {"harness": "claude", "session_id": "steward-1", "name": "hearting-b0",
                       "kind": "handoff", "ts": "2026-09-06T01:00:00Z"},
            "x": {"harness": "codex", "session_id": "x", "name": "x", "kind": "steer",
                  "ts": "2026-09-06T02:00:00Z"}})
        self._write_marker("claude", "steward-1", {
            "child-a": {"harness": "codex", "session_id": "child-a", "name": "a", "kind": "handoff",
                        "ts": "2026-09-06T03:00:00Z"},
            "child-b": {"harness": "claude", "session_id": "child-b", "name": "b", "kind": "watch",
                        "ts": "2026-09-06T01:00:00Z"},
            "-": {"harness": "unknown", "session_id": None, "name": "-", "kind": "watch",
                  "ts": "2026-09-06T02:00:00Z"}})
        self._write_marker("opencode", "oc-1", {})
        self._write_marker("claude", "old-launcher", {
            "c": {"harness": "codex", "session_id": "c", "name": "c", "kind": "steer",
                  "ts": "2026-09-06T01:00:00Z"}})          # the old `start` wrote a steer row
        self.assertEqual(set(peer_message.read_steward_markers()), {("claude", "steward-1")})
        self.assertEqual(self._marker_keys_on_disk(),
                         {("claude", "worker-1"), ("claude", "steward-1"), ("opencode", "oc-1"),
                          ("claude", "old-launcher")})
        self.assertFalse(peer_message.is_steward_marker({"session_id": "z", "targets": {
            "q": {"kind": "start", "ts": "1"}}}))                # legacy kind=start is not evidence
        marker = peer_message.read_steward_markers()[("claude", "steward-1")]
        self.assertEqual([e["session_id"] for e in peer_message.steward_evidence_targets(marker)],
                         ["child-b", None])
        self.assertFalse(peer_message.is_steward_marker({"session_id": "z", "targets": {
            "q": {"kind": "watch", "source": "handoff"}}}))       # a source that is not evidence
        self.assertTrue(peer_message.is_steward_marker({"session_id": "z", "targets": {
            "q": {"kind": "handoff", "source": "explicit"}}}))    # source wins over kind
        self.assertEqual(peer_message.steward_evidence_targets(None), [])
        self.assertEqual(peer_message.steward_evidence_targets({"targets": "junk"}), [])

    def test_prune_steward_markers_dry_run_lists_and_apply_removes_only_unevidenced(self):
        """Every run here names the temp root explicitly (`--root`): the default root set is
        the Fleet reader's, which includes the real per-user root."""
        root = str(peer_message.peer_state_root())
        stale = self._write_marker("claude", "worker-1", {
            "s": {"harness": "claude", "session_id": "s", "name": "n", "kind": "handoff", "ts": "1"}})
        empty = self._write_marker("claude", "worker-2", {})
        keep = self._write_marker("claude", "steward-1", {
            "c": {"harness": "codex", "session_id": "c", "name": "c", "kind": "watch", "ts": "1"}})
        broken = keep.parent / "broken.json"
        broken.write_text("{not json")
        with mock.patch("builtins.print") as print_mock:
            self.assertEqual(peer_message.main(["prune-steward-markers", "--root", root]), 2)
        lines = [c[0][0] for c in print_mock.call_args_list]
        self.assertEqual(lines[0], f"root={root}")
        self.assertTrue(lines[-1].startswith("prune-steward-markers mode=dry-run roots=1 "
                                             "roots_source=explicit markers=4 unevidenced=2 "
                                             "removed=0 unreadable=1"), lines[-1])
        cands = [l for l in lines if l.startswith("candidate ")]
        self.assertEqual(sorted(l.split()[2] for l in cands), ["worker-1", "worker-2"])
        self.assertIn("kinds=handoff", next(l for l in cands if " worker-1 " in l))
        for p in (stale, empty, keep, broken):
            self.assertTrue(p.exists())
        # a flag raised between the scan and the unlink survives (review #7)
        real_unlink = peer_message._unlink_unevidenced_marker
        def racing_unlink(path):
            if path == empty:
                peer_message.mark_steward("claude", "worker-2", {"harness": "codex", "session_id": "z",
                                                                 "name": "z"}, "watch", "9", source="watch")
            return real_unlink(path)
        with mock.patch("builtins.print") as print_mock, \
             mock.patch.object(peer_message, "_unlink_unevidenced_marker", side_effect=racing_unlink):
            self.assertEqual(peer_message.main(["prune-steward-markers", "--apply", "--root", root]), 0)
        lines = [c[0][0] for c in print_mock.call_args_list]
        self.assertTrue(lines[-1].startswith("prune-steward-markers mode=apply roots=1 "
                                             "roots_source=explicit markers=4 unevidenced=2 "
                                             "removed=1 unreadable=1"), lines[-1])
        self.assertTrue(any(l.startswith("removed claude worker-1 ") for l in lines))
        self.assertTrue(any(l.startswith("kept:now-evidenced claude worker-2 ") for l in lines))
        self.assertFalse(stale.exists())
        self.assertTrue(empty.exists()); self.assertTrue(keep.exists()); self.assertTrue(broken.exists())
        # clean root → dry-run exits 0
        with mock.patch("builtins.print") as print_mock:
            self.assertEqual(peer_message.main(["prune-steward-markers", "--root", root]), 0)
        self.assertIn("unevidenced=0", print_mock.call_args[0][0])

    def test_prune_default_roots_are_the_fleet_readers_and_are_printed(self):
        roots, source = peer_message.steward_marker_roots()
        self.assertEqual(source, "fleet-reader")
        self.assertEqual(roots[0], peer_message.peer_state_root())     # chain index 0 = the writer's root
        fake = self.root / "fake-root"
        (fake / "peer-steward" / "codex").mkdir(parents=True)
        (fake / "peer-steward" / "codex" / "t.json").write_text(json.dumps(
            {"session_id": "t", "targets": {"a": {"kind": "steer", "ts": "1"}}}))
        with mock.patch("builtins.print") as print_mock, \
             mock.patch.object(peer_message, "steward_marker_roots", return_value=([fake], "fleet-reader")):
            self.assertEqual(peer_message.main(["prune-steward-markers"]), 2)
        lines = [c[0][0] for c in print_mock.call_args_list]
        self.assertEqual(lines[0], f"root={fake}")
        self.assertIn("roots=1 roots_source=fleet-reader markers=1 unevidenced=1", lines[-1])
        self.assertTrue((fake / "peer-steward" / "codex" / "t.json").exists())

    def test_claude_session_name_reads_the_registry_by_session_id(self):
        cfg = self.root / "cfg"
        (cfg / "sessions").mkdir(parents=True)
        (cfg / "sessions" / "123.json").write_text(json.dumps(
            {"sessionId": "sid-a", "name": "hearting-46", "nameSource": "derived"}))
        (cfg / "sessions" / "bad.json").write_text("{not json")
        self.assertEqual(peer_message.claude_session_name("sid-a", config_dir=str(cfg)), "hearting-46")
        self.assertIsNone(peer_message.claude_session_name("sid-zz", config_dir=str(cfg)))
        self.assertIsNone(peer_message.claude_session_name("", config_dir=str(cfg)))


class UsableSessionIdTest(_TmpRootMixin, unittest.TestCase):
    """F-101i input guard — a value that cannot identify a session never becomes one.

    Measured 2026-09-03: a sender emitted the trailer's documentation form verbatim, so
    `(peer-from: claude <sid> hearting-46)` put the literal string `<sid>` in four ledger
    records and created a `<sid>.jsonl` shard beside the real per-session ones.
    """

    def test_real_ids_pass_through_unchanged(self):
        for sid in ("10000095-0000-4000-8000-0000000000a4", "01000009-0000-7000-8000-00000000000f",
                    "ses_7f3a19c2b0004e11", "sid-a"):
            with self.subTest(sid=sid):
                self.assertEqual(peer_message.usable_session_id(sid), sid)

    def test_placeholders_and_absent_markers_are_not_identities(self):
        for sid in ("<sid>", "-", "", "   ", None, "<session_id>", ".", ".."):
            with self.subTest(sid=sid):
                self.assertIsNone(peer_message.usable_session_id(sid))

    def test_a_separator_never_reaches_the_ledger_filename(self):
        for sid in ("../../escape", "a/b", "a\\b", "a b"):
            with self.subTest(sid=sid):
                self.assertIsNone(peer_message.usable_session_id(sid))

    def test_trailer_parse_drops_an_unsubstituted_placeholder(self):
        parsed = peer_message.parse_peer_trailer("body\n(peer-from: claude <sid> hearting-46)")
        self.assertEqual(parsed["harness"], "claude")
        self.assertIsNone(parsed["session_id"])
        self.assertEqual(parsed["name"], "hearting-46")

    def test_trailer_parse_keeps_a_real_id(self):
        parsed = peer_message.parse_peer_trailer(
            "body\n(peer-from: claude 10000095-0000-4000-8000-0000000000a4 hearting-18)")
        self.assertEqual(parsed["session_id"], "10000095-0000-4000-8000-0000000000a4")

    def test_the_module_own_absent_marker_round_trips_as_absent(self):
        """`peer_trailer` writes `-` when it has no id; parsing it back must not mint one."""
        text = peer_message.peer_trailer("claude", None, "hearting-46")
        self.assertIn("(peer-from: claude [?]", text)
        self.assertIsNone(peer_message.parse_peer_trailer(text)["session_id"])

    def test_unusable_sender_shards_to_unknown_not_to_a_junk_sibling(self):
        for sid in ("<sid>", "-", ""):
            with self.subTest(sid=sid):
                self.assertEqual(peer_message._ledger_path(sid).name, "unknown.jsonl")
        self.assertEqual(peer_message._ledger_path("sid-a").name, "sid-a.jsonl")

    def test_record_stores_no_placeholder_on_either_endpoint(self):
        rc = peer_message.cmd_record(peer_message.argparse.Namespace(
            from_harness="claude", from_session_id="<sid>", from_project="hearting",
            from_name="hearting-46", to_harness="claude", to_session_id="<sid>",
            to_name="hearting-18", kind="notice", surface="herdr", status="received",
            receipt=None, ref=[], body_file=None, body_stdin=False))
        self.assertEqual(rc, 0)
        shard = peer_message._ledger_path("")
        rec = json.loads(shard.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["from"]["session_id"], "")
        self.assertNotIn("session_id", rec["to"])
        # The name is still carried, so `✉` counters and the notice keep working.
        self.assertEqual(rec["from"]["name"], "hearting-46")


class PendingPeerTest(_TmpRootMixin, unittest.TestCase):
    sender = {"harness": "codex", "session_id": "sender", "name": "original"}
    recipient = {"harness": "codex", "session_id": "recipient"}

    def prepare_reference(self, body, recipient=None, sender=None, **kwargs):
        sender = sender or self.sender
        recipient = recipient or self.recipient
        evidence = {
            "schema": "peer-read-access-observation-v1",
            "observed_at": time.monotonic(),
            "recipient": {"harness": recipient["harness"],
                          "session_id": recipient["session_id"], "pane_id": "w1:pTest"},
            "local_process": {"pid": os.getpid(), "start": "1", "argv": ["codex"],
                              "pid_namespace": "test"},
        }
        with mock.patch.object(peer_message, "_reference_local_process_matches", return_value=True):
            return peer_message.prepare_peer_message(
                body, sender, recipient, reference_evidence=evidence, **kwargs)

    def pending(self, body="original peer body", **kwargs):
        return self.prepare_reference(body, defer=True, **kwargs)

    def install_native_observation(self, ref, text, *, item_json=None):
        home = Path(os.environ["CODEX_HOME"])
        control = home / "app-server-control"
        sessions = home / "sessions"
        control.mkdir(parents=True)
        sessions.mkdir()
        home.chmod(0o700)
        control.chmod(0o700)
        sessions.chmod(0o700)
        rollout = sessions / "fixture.jsonl"
        rollout.write_bytes(b"")
        rollout.chmod(0o600)

        state_path = home / "state_5.sqlite"
        state = sqlite3.connect(state_path)
        state.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, history_mode TEXT)")
        state.execute("INSERT INTO threads VALUES (?, ?, 'paginated')",
                      (self.recipient["session_id"], str(rollout)))
        state.commit()
        state.close()
        state_path.chmod(0o600)

        item = {"type": "userMessage", "clientId": "delivery-peer-" + ref,
                "content": [{"type": "text", "text": text, "text_elements": []}]}
        serialized_item = item_json if item_json is not None else json.dumps(item)
        history_path = home / "thread_history_1.sqlite"
        history = sqlite3.connect(history_path)
        history.executescript("""
            CREATE TABLE thread_turns (
                thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, status TEXT,
                PRIMARY KEY(thread_id, turn_id)
            );
            CREATE TABLE thread_items (
                thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, item_id TEXT NOT NULL,
                item_json TEXT NOT NULL, item_type TEXT NOT NULL, rollout_ordinal INTEGER,
                PRIMARY KEY(thread_id, turn_id, item_id)
            );
            CREATE INDEX idx_thread_items_user_messages
                ON thread_items(thread_id, rollout_ordinal) WHERE item_type='userMessage';
            CREATE TABLE thread_history_projection_state (
                thread_id TEXT PRIMARY KEY, next_rollout_byte_offset INTEGER,
                next_rollout_ordinal INTEGER
            );
        """)
        thread_id = self.recipient["session_id"]
        history.execute("INSERT INTO thread_turns VALUES (?, 'turn-1', 'completed')", (thread_id,))
        history.execute("INSERT INTO thread_items VALUES (?, 'turn-1', 'item-1', ?, 'userMessage', 1)",
                        (thread_id, serialized_item))
        history.execute("INSERT INTO thread_history_projection_state VALUES (?, 0, 2)",
                        (thread_id,))
        history.commit()
        history.close()
        history_path.chmod(0o600)

    def test_recipient_scan_only_checks_settlement_for_exact_receiver_or_sender(self):
        _text, wanted = self.pending()
        _text, foreign = self.pending("foreign", recipient={
            "harness": "claude", "session_id": "another-recipient"}, sender={
                "harness": "claude", "session_id": "foreign-sender"})
        seen = []

        def settled(row, **_kwargs):
            seen.append(row["ref"])
            return False

        with mock.patch.object(peer_message, "_registered_delivery_settled", side_effect=settled):
            rows = list(peer_message._pending_rows(recipient=self.recipient))
        self.assertEqual([row["ref"] for row in rows], [wanted])
        self.assertEqual(seen, [wanted])

        seen.clear()
        with mock.patch.object(peer_message, "_registered_delivery_settled", side_effect=settled):
            rows = list(peer_message._pending_rows(sender=self.sender))
        self.assertEqual([row["ref"] for row in rows], [wanted])
        self.assertEqual(seen, [wanted])
        self.assertNotEqual(wanted, foreign)

    def test_filtered_scan_still_quarantines_malformed_foreign_rows(self):
        _text, wanted = self.pending()
        outside = self.tmp_root / "outside"
        outside.write_bytes(b"foreign")
        malformed = peer_message._pending_dir() / ("f" * 32 + ".json")
        malformed.symlink_to(outside)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            rows = list(peer_message._pending_rows(recipient=self.recipient))
        self.assertEqual([row["ref"] for row in rows], [wanted])
        self.assertIn("peer-pending-invalid", errors.getvalue())
        quarantine = malformed.parent.parent / "quarantine"
        self.assertEqual(len(list(quarantine.rglob(malformed.name))), 1)

    def test_future_pending_schema_is_preserved_without_quarantine(self):
        text, ref = self.pending()
        path = peer_message._pending_path(ref)
        row = json.loads(path.read_bytes())
        row["schema_version"] = 2
        row["future_field"] = {"opaque": [1, 2, 3]}
        raw = json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        path.write_bytes(raw)
        path.chmod(0o600)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(peer_message.pending_messages(self.recipient), [])
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(errors.getvalue(), "")
        quarantine = path.parent.parent / "quarantine"
        self.assertFalse(quarantine.exists())
        with self.assertRaises(peer_message.UnsupportedPendingSchema):
            peer_message._read_pending(ref)
        with self.assertRaises(peer_message.UnsupportedPendingSchema):
            peer_message.receive_peer_message(text, self.recipient)
        self.assertEqual(path.read_bytes(), raw)

    def test_production_read_scope_source_is_codex_adapter_contract_only(self):
        self.assertTrue(peer_message._codex_model_read_access(self.recipient))
        self.assertFalse(peer_message._codex_model_read_access(
            {"harness": "claude", "session_id": "claude-session"}))
        self.assertFalse(peer_message._codex_model_read_access(
            {"harness": "opencode", "session_id": "opencode-session"}))
        self.assertFalse(peer_message._codex_model_read_access(
            {"harness": "codex", "session_id": None}))

    def test_unknown_or_unproven_access_keeps_complete_source_inline(self):
        body = "[steer] complete request\n" + "detail " * 2000 + "\n실행하지 말 것; STFT 크기 하한 1e-5 유지"
        recipients = (
            {"harness": "unknown", "session_id": None},
            {"harness": "claude", "session_id": "other-runtime"},
            {"harness": "codex", "session_id": "sidless", "pane_id": "w1:pNew"},
            self.recipient,
        )
        for recipient in recipients:
            with self.subTest(recipient=recipient):
                text, ref = peer_message.prepare_peer_message(
                    body, self.sender, recipient, defer=True)
                self.assertIn(body.rstrip("\n"), text)
                self.assertLessEqual(len(text.encode("utf-8")), peer_message._PENDING_BYTES)
                self.assertIsNone(peer_message._read_transfer_record(ref).get("body_ref"))


    def test_private_payload_preserves_body_endpoints_refs_and_digest(self):
        text, ref = self.pending(refs=["original-proof"])
        row = peer_message._read_pending(ref)
        self.assertEqual(row["text"], text)
        self.assertEqual(row["from"], self.sender)
        self.assertEqual(row["to"], self.recipient)
        self.assertEqual(row["refs"], ["original-proof"])
        self.assertEqual(row["body_sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(stat.S_IMODE(peer_message._pending_path(ref).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(peer_message._pending_dir().stat().st_mode), 0o700)
        self.assertFalse(self._ledger_file("sender").exists())

    def test_long_message_reference_preserves_raw_bytes_and_survives_receipt(self):
        body = ("[steer] header\r\n" + "중요한 설명 with English data " * 140
                + "\r\n실행하지 말 것\r\nSTFT 크기 하한 1e-5·위상 유지\n")
        text, ref = self.pending(body, refs=["proof-ref"])
        row = peer_message._read_pending(ref)
        transfer = peer_message._read_transfer_record(ref)
        payload = peer_message.read_peer_payload(ref)
        path = Path(payload["path"])
        raw = body.encode("utf-8")

        self.assertLessEqual(len(text.encode("utf-8")), peer_message._BODY_REFERENCE_ENVELOPE_BYTES)
        self.assertNotIn("STFT 크기 하한", text)
        self.assertIn(str(path), text)
        self.assertEqual(payload["body"], body)
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(row["body_ref"], transfer["body_ref"])
        self.assertEqual(row["body_sha256"], hashlib.sha256(text.encode("utf-8")).hexdigest())
        self.assertEqual(row["source_sha256"], hashlib.sha256(body.rstrip("\n").encode("utf-8")).hexdigest())
        self.assertEqual(transfer["body_ref"]["raw_size_bytes"], len(raw))
        self.assertEqual(transfer["body_ref"]["payload_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(transfer["body_ref"]["source_sha256"], row["source_sha256"])
        self.assertNotIn(body, json.dumps(transfer, ensure_ascii=False))

        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
        received = peer_message._read_pending(ref)
        self.assertEqual(received["state"], "received")
        self.assertIsNone(received["text"])
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(peer_message.read_peer_payload(ref)["body"], body)

    def test_reference_and_wire_share_one_trailer_with_exact_sender_identity(self):
        sender = dict(self.sender, pane_id="w:sender")
        with mock.patch.object(peer_message, "peer_alias", side_effect=["[93]", "[92]"]) as alias:
            text, ref = self.pending("한글 " * 1800, sender=sender)
        self.assertEqual(alias.call_count, 1)
        self.assertIn("[93]", text)
        self.assertNotIn("pane=", text)
        self.assertNotIn("sid=", text)
        self.assertLessEqual(len(text.encode("utf-8")), 1024)
        self.assertEqual(peer_message.parse_peer_trailer(text, self.recipient)["session_id"],
                         sender["session_id"])
        self.assertIsNotNone(peer_message._read_transfer_record(ref).get("body_ref"))

    def test_reference_with_identity_larger_than_cap_falls_back_to_complete_inline_body(self):
        sender = dict(self.sender, name="x" * 1200, pane_id="w:sender")
        body = "한글 " * 1800
        text, ref = self.pending(body, sender=sender)
        self.assertIn(body, text)
        self.assertIn("x" * 1200, text)
        self.assertIsNone(peer_message._read_transfer_record(ref).get("body_ref"))
        self.assertEqual(peer_message.parse_peer_trailer(text, self.recipient)["session_id"],
                         sender["session_id"])

    def test_reference_threshold_is_utf8_bytes_and_no_trailer_stays_inline(self):
        bodies = ("한" * 682 + "a", "한" * 682 + "ab", "한" * 683)
        self.assertEqual([len(body.encode("utf-8")) for body in bodies], [2047, 2048, 2049])
        for body in bodies:
            with self.subTest(raw_bytes=len(body.encode("utf-8"))):
                text, ref = self.pending(body)
                descriptor = peer_message._read_transfer_record(ref).get("body_ref")
                self.assertEqual(descriptor is not None, len(body.encode("utf-8")) > 2048)
                if descriptor:
                    self.assertLessEqual(len(text.encode("utf-8")), 1024)
                    self.assertEqual(peer_message.read_peer_payload(ref)["body"], body)
                else:
                    self.assertTrue(text.startswith(body))

        long_body = "inline only " * 300
        text, ref = peer_message.prepare_peer_message(
            long_body, self.sender, self.recipient, defer=True, with_trailer=False)
        self.assertEqual(text, long_body)
        self.assertNotIn("body_ref", peer_message._read_pending(ref))
        self.assertNotIn("body_ref", peer_message._read_transfer_record(ref))
        self.assertFalse((peer_message.peer_state_root() / "peer-messages" / "payloads" / (ref + ".txt")).exists())

    def test_long_retry_reuses_exact_reference_and_different_tail_does_not(self):
        body = "[steer] same preview\n" + "proof data " * 300 + "\nfinal condition A"
        text, ref = self.pending(body)
        retry = peer_message.prepare_peer_message(
            body, dict(self.sender, name="renamed"), self.recipient, defer=True)
        self.assertEqual(retry, (text, ref))
        changed = body[:-1] + "B"
        different = self.prepare_reference(changed, defer=True)
        self.assertNotEqual(different[1], ref)
        self.assertEqual(peer_message.read_peer_payload(different[1])["body"], changed)

    def test_payload_publication_failure_falls_back_to_complete_inline_body(self):
        body = "[steer] fallback\n" + "fallback detail " * 180
        with mock.patch.object(peer_message, "_write_body_payload", side_effect=PermissionError("read-only")):
            text, ref = self.pending(body)
        self.assertTrue(text.startswith(body.rstrip("\n")))
        self.assertNotIn("body_ref", peer_message._read_pending(ref))
        self.assertNotIn("body_ref", peer_message._read_transfer_record(ref))
        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)

    def test_missing_or_changed_reference_payload_never_receipts(self):
        body = "[steer] message\n" + "integrity proof " * 200
        text, ref = self.pending(body)
        path = Path(peer_message.read_peer_payload(ref)["path"])
        original = path.read_bytes()
        path.write_bytes(b"X" + original[1:])
        with self.assertRaisesRegex(ValueError, "digest-invalid"):
            peer_message._read_pending(ref)
        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 1)
        pending = json.loads(peer_message._pending_path(ref).read_text())
        self.assertEqual(pending["state"], "pending")
        self.assertFalse(self._ledger_file("sender").exists())

        path.write_bytes(original)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "file-unsafe"):
            peer_message._read_pending(ref)
        path.chmod(0o600)
        path.unlink()
        path.symlink_to(self.tmp_root / "outside")
        with self.assertRaises(OSError):
            peer_message._read_pending(ref)

    def test_ambiguous_payload_roots_fail_closed(self):
        body = "[steer] duplicate roots\n" + "same payload " * 200
        _text, ref = self.pending(body)
        source = Path(peer_message.read_peer_payload(ref)["path"])
        duplicate_root = self.tmp_root / "other-state"
        duplicate = duplicate_root / "peer-messages" / "payloads" / (ref + ".txt")
        duplicate.parent.mkdir(mode=0o700, parents=True)
        duplicate.write_bytes(source.read_bytes())
        duplicate.chmod(0o600)
        with mock.patch.object(peer_message, "steward_marker_roots", return_value=([duplicate_root], "fixture")):
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                peer_message.read_peer_payload(ref)

    def test_pending_retry_reuses_ref_but_different_body_or_sid_does_not(self):
        text, ref = self.pending()
        renamed = dict(self.sender, name="renamed")
        self.assertEqual(peer_message.prepare_peer_message("original peer body", renamed, self.recipient), (text, ref))
        self.assertNotEqual(self.pending("different body")[1], ref)
        for changed in (dict(self.recipient, session_id="fork"), dict(self.recipient, harness="claude")):
            self.assertNotEqual(peer_message.prepare_peer_message("original peer body", self.sender, changed, defer=True)[1], ref)
            self.assertNotIn(ref, [r["ref"] for r in peer_message.pending_messages(changed)])

    def test_sidless_pending_stays_on_its_exact_pane_until_a_session_is_observed(self):
        recipient = {"harness": "codex", "session_id": None, "name": "fresh",
                     "pane_id": "w1:pX"}
        process = {"schema": "peer-first-input-process-v1", "harness": "codex",
                   "pane_id": "w1:pX", "pid": os.getpid(), "start": "123",
                   "pid_namespace": os.readlink("/proc/self/ns/pid")}
        body = "[steer] unresolved pane\n" + "detail " * 400 + "\n실행하지 말 것; STFT 크기 하한 1e-5"
        text, ref = peer_message.prepare_peer_message(
            body, self.sender, recipient, defer=True, first_input_process=process)
        row = peer_message._read_pending(ref)
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["to"], recipient)
        self.assertIn(body.rstrip("\n"), text)
        self.assertIsNone(peer_message._read_transfer_record(ref).get("body_ref"))
        self.assertIsNone(peer_message.pending_delivery_recipient(row))
        self.assertIsNone(peer_message.bind_pending_recipient(
            ref, {"harness": "codex", "session_id": "new-thread", "pane_id": "w1:pOther"},
            process_proof=process))
        changed = dict(process, pid=os.getpid() + 1)
        self.assertIsNone(peer_message.bind_pending_recipient(
            ref, {"harness": "codex", "session_id": "new-thread", "pane_id": "w1:pX"},
            process_proof=changed))
        bound = peer_message.bind_pending_recipient(
            ref, {"harness": "codex", "session_id": "new-thread", "pane_id": "w1:pX"},
            process_proof=process)
        self.assertEqual(peer_message.pending_delivery_recipient(bound), bound["bound_to"])
        self.assertEqual(bound["text"], text)
        self.assertIsNone(bound.get("body_ref"))
        parsed = peer_message.parse_peer_trailer(
            text, {"harness": "codex", "session_id": "new-thread"}, include_ref=True)
        self.assertEqual(parsed["transfer_ref"], ref)
        self.assertIsNone(peer_message.bind_pending_recipient(
            ref, {"harness": "codex", "session_id": "different-thread", "pane_id": "w1:pX"},
            process_proof=process))

    def test_no_trailer_pending_is_observed_as_queued_without_claiming_receiver_ack(self):
        recipient = {"harness": "claude", "session_id": None, "name": "fresh",
                     "pane_id": "w2:p1"}
        process = {"schema": "peer-first-input-process-v1", "harness": "claude",
                   "pane_id": "w2:p1", "pid": os.getpid(), "start": "123",
                   "pid_namespace": os.readlink("/proc/self/ns/pid")}
        text, ref = peer_message.prepare_peer_message(
            "plain user message", self.sender, recipient, defer=True, with_trailer=False,
            first_input_process=process)
        self.assertEqual(text, "plain user message")
        row = peer_message._read_pending(ref)
        self.assertTrue(row["no_trailer"])
        bound = peer_message.bind_pending_recipient(
            ref, {"harness": "claude", "session_id": "resolved-session", "pane_id": "w2:p1"},
            process_proof=process)
        claim = peer_message.claim_pending_herdr(ref, peer_message.pending_delivery_recipient(bound))
        self.assertIsNotNone(claim)
        self.assertTrue(peer_message.mark_pending_queued(ref))
        current = peer_message._read_pending(ref)
        self.assertEqual(current["state"], "queued")
        self.assertIsNone(current.get("rpc_claim"))
        self.assertIsNone(peer_message.parse_peer_trailer(text, {
            "harness": "claude", "session_id": "resolved-session"}, include_ref=True))

    def test_sidless_first_input_claim_submits_once_and_only_exact_trailer_receives(self):
        recipient = {"harness": "codex", "session_id": None, "name": "fresh",
                     "pane_id": "w1:pX"}
        process = {"schema": "peer-first-input-process-v1", "harness": "codex",
                   "pane_id": "w1:pX", "pid": os.getpid(), "start": "123",
                   "pid_namespace": os.readlink("/proc/self/ns/pid")}
        text, ref = peer_message.prepare_peer_message(
            "[steer] first peer turn", self.sender, recipient, defer=True,
            first_input_process=process)
        self.assertIsNone(peer_message.bind_pending_recipient(
            ref, {"harness": "codex", "session_id": "new-thread", "pane_id": "w1:pX"}))
        claim = peer_message.claim_pending_first_input(ref,
            {"harness": "codex", "pane_id": "w1:pX"}, process)
        self.assertIsNotNone(claim)
        self.assertIsNone(peer_message.claim_pending_first_input(ref,
            {"harness": "codex", "pane_id": "w1:pX"}, process))
        self.assertTrue(peer_message.mark_pending_prompt_queued(
            ref, claim["rpc_claim"], receipt="native-first-input-submitted"))
        queued = peer_message._read_pending(ref)
        self.assertEqual((queued["state"], queued["receipt"]),
                         ("queued", "native-first-input-submitted"))
        self.assertNotIn("bound_to", queued)
        self.assertEqual(peer_message.receive_peer_message("text without the sealed trailer", {
            "harness": "codex", "session_id": "new-thread"}), 0)
        self.assertEqual(peer_message._read_pending(ref)["state"], "queued")
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=False):
            self.assertEqual(peer_message.receive_peer_message(text, {
                "harness": "codex", "session_id": "new-thread"}), 0)
        self.assertIsNone(peer_message._read_pending(ref).get("bound_to"))
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=True):
            self.assertEqual(peer_message.receive_peer_message(text, {
                "harness": "codex", "session_id": "new-thread"}), 0)
        received = peer_message._read_pending(ref)
        self.assertEqual((received["state"], received["receipt"],
                          received["bound_to"]["session_id"]),
                         ("received", "exact-peer-ref", "new-thread"))
        records = [json.loads(line) for line in
                   self._ledger_file(self.sender["session_id"]).read_text().splitlines()]
        notices = [row for row in records
                   if row.get("transfer_ref") == ref and row.get("kind") == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual((notices[0]["from"]["harness"], notices[0]["from"]["session_id"],
                          notices[0]["to"]["session_id"]),
                         (self.sender["harness"], self.sender["session_id"], "new-thread"))

    def test_codex_receiver_proof_matches_original_pid_start_namespace_and_pane(self):
        if str(_HERE) not in sys.path:
            sys.path.insert(0, str(_HERE))
        import pane_ownership
        proof = {"schema": "peer-first-input-process-v1", "harness": "codex",
                 "pane_id": "w1:pX", "pid": 4242, "start": "123",
                 "pid_namespace": "pid:[77]"}
        binding = {"pid": 4242, "pid_start": "123", "pane": "w1:pX"}
        real_readlink = os.readlink
        def readlink(target, namespace="pid:[77]", own_namespace="pid:[77]"):
            if str(target) == "/proc/4242/ns/pid":
                return namespace
            if str(target) == "/proc/self/ns/pid":
                return own_namespace
            return real_readlink(target)
        with mock.patch.object(peer_message.os, "readlink", side_effect=readlink), \
             mock.patch.object(pane_ownership, "codex_tui_process_bindings", return_value=[binding]):
            self.assertTrue(peer_message._first_input_process_is_current(proof, "thread-new"))
        for changed in (dict(binding, pid=4243), dict(binding, pid_start="456"),
                        dict(binding, pane="w1:pOther")):
            with self.subTest(binding=changed), \
                 mock.patch.object(peer_message.os, "readlink", side_effect=readlink), \
                 mock.patch.object(pane_ownership, "codex_tui_process_bindings",
                                   return_value=[changed]):
                self.assertFalse(peer_message._first_input_process_is_current(
                    proof, "thread-new"))
        with mock.patch.object(peer_message.os, "readlink",
                               side_effect=lambda target: readlink(target, namespace="pid:[other]")), \
             mock.patch.object(pane_ownership, "codex_tui_process_bindings", return_value=[binding]):
            self.assertFalse(peer_message._first_input_process_is_current(proof, "thread-new"))

    def test_sidless_old_rows_without_process_proof_remain_unbindable(self):
        recipient = {"harness": "codex", "session_id": None, "name": "fresh",
                     "pane_id": "w1:pX"}
        _text, ref = peer_message.prepare_peer_message(
            "old pending message", self.sender, recipient, defer=True)
        self.assertIsNone(peer_message.pending_first_input_process(peer_message._read_pending(ref)))
        self.assertIsNone(peer_message.bind_pending_recipient(
            ref, {"harness": "codex", "session_id": "new-thread", "pane_id": "w1:pX"}))

    def test_exact_claude_prompt_claim_can_be_queued_but_only_receiver_ref_acks(self):
        recipient = {"harness": "claude", "session_id": "claude-target"}
        text, ref = peer_message.prepare_peer_message(
            "one guarded native prompt", self.sender, recipient, defer=True)
        claimed = peer_message.claim_pending_herdr(ref, recipient)
        self.assertIsNotNone(claimed)
        foreign_claim = dict(claimed["rpc_claim"], token="different-claim")
        self.assertFalse(peer_message.mark_pending_prompt_queued(ref, foreign_claim))
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")

        self.assertTrue(peer_message.mark_pending_prompt_queued(ref, claimed["rpc_claim"]))
        queued = peer_message._read_pending(ref)
        self.assertEqual((queued["state"], queued["receipt"], queued["text"]),
                         ("queued", "claude-pty-prompt-submitted", text))
        self.assertIsNone(queued.get("rpc_claim"))
        self.assertEqual(peer_message.receive_peer_message(text, recipient), 0)
        received = peer_message._read_pending(ref)
        self.assertEqual((received["state"], received["receipt"]),
                         ("received", "exact-peer-ref"))

    def test_claude_prompt_queue_transition_rejects_no_trailer_and_other_receipts(self):
        recipient = {"harness": "claude", "session_id": "claude-target"}
        _text, ref = peer_message.prepare_peer_message(
            "no trailer", self.sender, recipient, defer=True, with_trailer=False)
        claimed = peer_message.claim_pending_herdr(ref, recipient)
        self.assertIsNotNone(claimed)
        self.assertFalse(peer_message.mark_pending_prompt_queued(ref, claimed["rpc_claim"]))
        self.assertFalse(peer_message.mark_pending_prompt_queued(
            ref, claimed["rpc_claim"], receipt="invented-receive"))
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")

    def test_opencode_receive_requires_the_queued_native_id_and_is_idempotent(self):
        recipient = {"harness": "opencode", "session_id": "opencode-root"}
        _text, ref = peer_message.prepare_peer_message(
            "이어서해", self.sender, recipient, defer=True, with_trailer=False,
            receipt="session-tidy-continue")
        claim = peer_message.argparse.Namespace(
            to_harness="opencode", to_session_id="opencode-root", claim=ref,
            queued=None, received=None, message_id=None)
        with mock.patch("builtins.print"):
            self.assertEqual(peer_message.cmd_pending(claim), 0)
        queued = peer_message.argparse.Namespace(
            to_harness="opencode", to_session_id="opencode-root", claim=None,
            queued=ref, received=None, message_id="native-message-1")
        self.assertEqual(peer_message.cmd_pending(queued), 0)
        resuming = peer_message.argparse.Namespace(
            to_harness="opencode", to_session_id="opencode-root", claim=None,
            queued=None, resuming=ref, received=None, message_id="native-message-1")
        self.assertEqual(peer_message.cmd_pending(resuming), 0)
        self.assertEqual(peer_message.cmd_pending(resuming), 1)
        self.assertTrue(peer_message._read_pending(ref)["resume_attempted"])
        received = peer_message.argparse.Namespace(
            to_harness="opencode", to_session_id="opencode-root", claim=None, resuming=None,
            queued=None, received=ref, message_id="foreign-message")
        self.assertEqual(peer_message.cmd_pending(received), 1)
        self.assertEqual(peer_message._read_pending(ref)["state"], "queued")
        received.message_id = "native-message-1"
        self.assertEqual(peer_message.cmd_pending(received), 0)
        original = self._ledger_file(self.sender["session_id"]).read_bytes()
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["text"], row["actual_message_id"]),
                         ("received", None, "native-message-1"))
        self.assertEqual(peer_message.cmd_pending(received), 0)
        self.assertEqual(self._ledger_file(self.sender["session_id"]).read_bytes(), original)

    def test_actual_receive_once_and_replay_does_not_rewrite_notice(self):
        text, ref = self.pending()
        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
        original = self._ledger_file("sender").read_bytes()
        received = peer_message._read_pending(ref)
        with mock.patch.object(peer_message, "_ack_registered_delivery",
                               wraps=peer_message._ack_registered_delivery) as repair_ack:
            self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
            repair_ack.assert_called_once_with(received)
        self.assertEqual(self._ledger_file("sender").read_bytes(), original)
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")
        self.assertIsNone(peer_message._read_pending(ref)["text"])
        row = json.loads(original)
        self.assertEqual(row["transfer_ref"], ref)
        self.assertEqual(row["delivery"]["status"], "received")
        self.assertNotIn("original peer body", original.decode())
        self.assertNotEqual(self.pending()[1], ref) # A later intentional message is new.

    def test_herdr_claim_is_atomic_and_receiver_ack_clears_it(self):
        recipient = dict(self.recipient, harness="claude")
        text, ref = peer_message.prepare_peer_message("deferred", self.sender, recipient, defer=True)
        ready = threading.Barrier(2)
        winners = []
        def claim():
            ready.wait(timeout=3)
            try:
                winners.append(peer_message.claim_pending_herdr(ref, recipient))
            except BlockingIOError:
                winners.append(None)
        workers = [threading.Thread(target=claim) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(sum(row is not None for row in winners), 1)
        row = peer_message._read_pending(ref)
        self.assertEqual(row["state"], "unverified")
        self.assertEqual(row["text"], text)
        self.assertIsNotNone(row["rpc_claim"])
        self.assertIsNone(peer_message.claim_pending_herdr(ref, recipient))
        self.assertEqual(peer_message.receive_peer_message(text, recipient), 0)
        received = peer_message._read_pending(ref)
        self.assertEqual(received["state"], "received")
        self.assertIsNone(received["rpc_claim"])
        self.assertEqual(received["receipt"], "exact-peer-ref")
        self.assertIsNone(peer_message.claim_pending_herdr(ref, recipient))

    def test_herdr_claim_rejects_a_different_recipient(self):
        _text, ref = self.pending()
        self.assertIsNone(peer_message.claim_pending_herdr(ref, dict(self.recipient, session_id="other")))
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")

    def test_unsent_claim_can_retry_but_receiver_ack_is_never_undone(self):
        text, ref = self.pending()
        first = peer_message.reserve_pending_herdr(ref, self.recipient)
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        self.assertTrue(peer_message.release_unsent_herdr_claim(first))
        second = peer_message.reserve_pending_herdr(ref, self.recipient)
        self.assertIsNotNone(second)
        self.assertFalse(peer_message.release_unsent_herdr_claim(first))
        writing = peer_message.begin_pending_write(second)
        self.assertEqual(writing["state"], "unverified")
        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
        self.assertFalse(peer_message.release_unsent_herdr_claim(second))
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")

    def test_pending_reservation_release_is_exact_and_never_releases_after_write(self):
        _text, ref = self.pending()
        reserved = peer_message.reserve_pending_herdr(ref, self.recipient)
        wrong_token = dict(reserved, rpc_claim=dict(reserved["rpc_claim"], token="wrong"))
        self.assertFalse(peer_message.release_pending_herdr_claim(wrong_token))
        self.assertEqual(peer_message._read_pending(ref)["rpc_claim"], reserved["rpc_claim"])
        self.assertTrue(peer_message.release_pending_herdr_claim(reserved))
        self.assertIsNone(peer_message._read_pending(ref).get("rpc_claim"))

        reserved = peer_message.reserve_pending_herdr(ref, self.recipient)
        with mock.patch("dispatch_contract.process_identity_disposition", return_value="live"):
            writing = peer_message.begin_pending_write(reserved, recipient=self.recipient)
        self.assertEqual(writing["state"], "unverified")
        self.assertFalse(peer_message.release_pending_herdr_claim(reserved))
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        self.assertEqual(peer_message._read_pending(ref)["rpc_claim"], writing["rpc_claim"])

        _text, queued_ref = self.pending("queued release fixture")
        queued = peer_message.reserve_pending_herdr(queued_ref, self.recipient)
        peer_message._save_pending(dict(queued, state="queued"))
        self.assertFalse(peer_message.release_pending_herdr_claim(queued))
        self.assertEqual(peer_message._read_pending(queued_ref)["state"], "queued")

        received_text, received_ref = self.pending("received release fixture")
        received = peer_message.reserve_pending_herdr(received_ref, self.recipient)
        self.assertEqual(peer_message.receive_peer_message(received_text, self.recipient), 0)
        self.assertFalse(peer_message.release_pending_herdr_claim(received))
        self.assertEqual(peer_message._read_pending(received_ref)["state"], "received")

    def test_prewrite_reservation_is_recoverable_but_unverified_is_not_replayed(self):
        _text, ref = self.pending()
        first = peer_message.reserve_pending_herdr(ref, self.recipient)
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        with mock.patch("dispatch_contract.process_identity_disposition", return_value="dead"):
            recovered = peer_message.reserve_pending_herdr(ref, self.recipient)
        self.assertNotEqual(first["rpc_claim"]["token"], recovered["rpc_claim"]["token"])
        with mock.patch("dispatch_contract.process_identity_disposition", return_value="live"):
            writing = peer_message.begin_pending_write(recovered)
        self.assertEqual(writing["state"], "unverified")
        self.assertFalse(peer_message.release_unsent_herdr_claim(writing))
        self.assertIsNone(peer_message.reserve_pending_herdr(ref, self.recipient))

    def test_begin_write_rejects_a_recipient_changed_after_reservation(self):
        _text, ref = self.pending()
        reserved = peer_message.reserve_pending_herdr(ref, self.recipient)
        changed = dict(self.recipient, session_id="different-recipient")
        self.assertIsNone(peer_message.begin_pending_write(reserved, recipient=changed))
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        writing = peer_message.begin_pending_write(reserved, recipient=self.recipient)
        self.assertEqual(writing["state"], "unverified")

    def test_sigkill_before_and_after_begin_write_preserves_at_most_once(self):
        child_code = "\n".join((
            "import importlib.util, json, os, sys",
            "from pathlib import Path",
            "sys.path.insert(0, str(Path(sys.argv[1]).resolve().parent))",
            "spec=importlib.util.spec_from_file_location('peer_message', sys.argv[1])",
            "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)",
            "ref, recipient, ready_fd, release_fd, mode, write_path=sys.argv[2:]",
            "recipient=json.loads(recipient)",
            "reserved=module.reserve_pending_herdr(ref, recipient)",
            "if reserved is None: print(module._read_pending(ref), recipient, file=sys.stderr); raise SystemExit(3)",
            "if mode == 'after':",
            " writing=module.begin_pending_write(reserved, recipient=recipient)",
            " if writing is None: raise SystemExit(4)",
            " with open(write_path, 'a') as output: output.write('write')",
            "os.write(int(ready_fd), b'R')",
            "os.read(int(release_fd), 1)",
        ))
        for mode in ("before", "after"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                _body, ref = peer_message.prepare_peer_message(
                    f"kill boundary fixture {mode}", self.sender, self.recipient, defer=True)
                writes = Path(tmp) / "writes.log"
                ready_read, ready_write = os.pipe()
                release_read, release_write = os.pipe()
                child = subprocess.Popen([
                    sys.executable, "-c", child_code, str(_HERE / "peer-message.py"), ref,
                    json.dumps(self.recipient), str(ready_write), str(release_read), mode, str(writes)],
                    cwd=_HERE.parent, env=os.environ.copy(),
                    pass_fds=(ready_write, release_read), stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE)
                os.close(ready_write)
                os.close(release_read)
                try:
                    if not select.select([ready_read], [], [], 10)[0]:
                        child.wait(timeout=5)
                        self.fail("child exited before barrier: code=%s stderr=%r" %
                                  (child.returncode, child.stderr.read()))
                    ready = os.read(ready_read, 1)
                    if ready != b"R":
                        child.wait(timeout=5)
                        self.fail("child exited before barrier: code=%s stderr=%r" %
                                  (child.returncode, child.stderr.read()))
                    child.kill()
                    child.wait(timeout=5)
                    if child.stderr:
                        child.stderr.close()
                finally:
                    os.close(ready_read)
                    os.close(release_write)
                if mode == "before":
                    reserved = peer_message.reserve_pending_herdr(ref, self.recipient)
                    self.assertIsNotNone(reserved)
                    writing = peer_message.begin_pending_write(reserved, recipient=self.recipient)
                    self.assertIsNotNone(writing)
                    with writes.open("a") as output:
                        output.write("write")
                else:
                    self.assertIsNone(peer_message.reserve_pending_herdr(ref, self.recipient))
                self.assertEqual(writes.read_text().splitlines(), ["write"])

    def test_opencode_reserve_and_begin_write_each_fit_their_own_timeout(self):
        from dispatch_contract import process_start_ticks
        recipient = {"harness": "opencode", "session_id": "opencode-latency"}
        claimant = {"pid": os.getpid(), "start": process_start_ticks(os.getpid())}
        env = {**os.environ, "AGENT_HOME": str(_HERE.parent)}
        reserve_ms, begin_ms = [], []
        for index in range(20):
            _body, ref = peer_message.prepare_peer_message(
                f"latency fixture {index}", self.sender, recipient, defer=True)
            reserve_start = time.monotonic()
            reserved = subprocess.run([
                sys.executable, str(_HERE / "peer-message.py"), "pending",
                "--to-harness", "opencode", "--to-session-id", recipient["session_id"],
                "--reserve", ref, "--claim-pid", str(claimant["pid"]),
                "--claim-start", claimant["start"]], env=env, text=True,
                capture_output=True, timeout=1.5)
            reserve_ms.append((time.monotonic() - reserve_start) * 1000)
            self.assertEqual(reserved.returncode, 0, reserved.stderr)
            claim = json.loads(reserved.stdout)["rpc_claim"]
            begin_start = time.monotonic()
            begun = subprocess.run([
                sys.executable, str(_HERE / "peer-message.py"), "pending",
                "--to-harness", "opencode", "--to-session-id", recipient["session_id"],
                "--begin-write", ref, "--claim-token", claim["token"],
                "--claim-pid", str(claimant["pid"]), "--claim-start", claimant["start"]],
                env=env, text=True, capture_output=True, timeout=1.5)
            begin_ms.append((time.monotonic() - begin_start) * 1000)
            self.assertEqual(begun.returncode, 0, begun.stderr)
            self.assertEqual(json.loads(begun.stdout)["state"], "unverified")
        total_ms = sum(reserve_ms) + sum(begin_ms)
        print("OpenCode transition latency: reserve_max_ms=%.1f begin_write_max_ms=%.1f "
              "total_added_ms=%.1f samples=20" %
              (max(reserve_ms), max(begin_ms), total_ms))
        self.assertLess(max(reserve_ms), 1500)
        self.assertLess(max(begin_ms), 1500)

    def test_claude_paste_wrapper_keeps_exact_ref_and_body(self):
        recipient = dict(self.recipient, harness="claude")
        for index, closing in enumerate(('</pasted_content>', '</pasted_content id="fe20">')):
            with self.subTest(closing=closing):
                text, ref = peer_message.prepare_peer_message(
                    "긴 원문 " * 60 + str(index), self.sender, recipient, defer=True)
                wrapped = '<pasted_content id="fe20">\n' + text + '\n' + closing
                peer_message.receive_peer_message(wrapped.replace("긴 원문", "변경", 1), recipient)
                self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
                peer_message.receive_peer_message(wrapped, dict(recipient, session_id="other"))
                self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
                peer_message.receive_peer_message("앞에 다른 본문\n" + wrapped, recipient)
                self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
                self.assertEqual(peer_message.receive_peer_message(wrapped, recipient), 0)
                self.assertEqual(peer_message._read_pending(ref)["state"], "received")

    def test_foreign_sid_or_changed_body_never_ack_pending(self):
        text, ref = self.pending()
        for actual, body in ((dict(self.recipient, session_id="fork"), text),
                             (self.recipient, "changed " + text)):
            peer_message.receive_peer_message(body, actual)
            self.assertEqual(peer_message._read_pending(ref)["state"], "pending")

    def test_payload_tamper_permissions_symlink_and_oversize_refused(self):
        text, ref = self.pending()
        path = peer_message._pending_path(ref)
        original = path.read_bytes()
        row = json.loads(original)
        row["to"]["session_id"] = "other"
        path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError, "binding-invalid"):
            peer_message._read_pending(ref)
        path.write_bytes(original)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "file-unsafe"):
            peer_message._read_pending(ref)
        path.chmod(0o600)
        path.unlink()
        path.symlink_to(self.tmp_root / "outside")
        with self.assertRaises(OSError):
            peer_message._read_pending(ref)
        path.unlink() # Remove this fixture's unsafe link before independent size check.
        long_text, long_ref = self.pending("x" * 16384)
        self.assertLessEqual(len(long_text.encode("utf-8")), 1024)
        self.assertEqual(len(peer_message.read_peer_payload(long_ref)["body"]), 16384)

    def test_same_ref_claim_is_nonblocking_without_blocking_other_recipient(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        other = dict(self.recipient, session_id="other-recipient")
        with peer_message.pending_lock(ref):
            with self.assertRaises(BlockingIOError):
                peer_message.deliver_pending_codex(ref)
            ordinary = peer_message.prepare_peer_message("ordinary body", self.sender, other)
            deferred = peer_message.prepare_peer_message("deferred body", self.sender, other, defer=True)
            with mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}):
                self.assertEqual(peer_message.deliver_pending_codex(deferred[1])["status"], "queued")
        self.assertTrue(ordinary[0].startswith("ordinary body"))
        self.assertEqual(peer_message._read_pending(ref)["text"], text)

    @contextlib.contextmanager
    def another_look(self, ref):
        """Another reader holds the row for a moment, as a window's hook or a second offer does."""
        looking = threading.Event()

        def look():
            with peer_message.pending_lock(ref):
                looking.set()
                time.sleep(0.1)
        reader = threading.Thread(target=look)
        reader.start()
        self.assertTrue(looking.wait(5))
        try:
            yield
        finally:
            reader.join()

    def test_a_refused_offer_gives_its_claim_back_while_another_look_holds_the_row(self):
        # Kept instead, the claim stands as long as its live process, and nobody can send the row.
        recipient = dict(self.recipient, harness="claude")
        _text, ref = peer_message.prepare_peer_message("given back", self.sender, recipient, defer=True)
        for give_back in (peer_message.release_pending_herdr_claim, peer_message.release_unsent_herdr_claim):
            reserved = peer_message.reserve_pending_herdr(ref, recipient, receipt="session-shell-inflight")
            with self.another_look(ref):
                self.assertTrue(give_back(reserved))
        reserved = peer_message.reserve_pending_herdr(ref, recipient, receipt="session-shell-inflight")
        writing = peer_message.begin_pending_write(reserved, recipient=recipient, receipt="session-shell-inflight")
        with self.another_look(ref):
            self.assertTrue(peer_message.release_unstarted_pending_write(writing))
        self.assertTrue(peer_message.reserve_pending_herdr(ref, recipient, receipt="session-shell-inflight"))

    def test_a_refused_codex_offer_gives_its_claim_back_while_another_look_holds_the_row(self):
        import codex_queue_delivery as queue
        _text, ref = self.pending()
        with contextlib.ExitStack() as looks:
            def refused(*_args, **_kwargs):
                looks.enter_context(self.another_look(ref))
                raise queue.QueueDeliveryError("queue-endpoint-unavailable")
            with mock.patch.object(queue, "send_at_least_once", side_effect=refused):
                self.assertEqual(peer_message.deliver_pending_codex(ref)["reason"], "queue-endpoint-unavailable")
        self.assertIsNone(peer_message._read_pending(ref)["rpc_claim"])
        with mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}):
            self.assertEqual(peer_message.deliver_pending_codex(ref)["status"], "queued")

    def test_unrelated_damaged_row_does_not_block_healthy_prepare_or_drain(self):
        text, ref = self.pending()
        damaged = peer_message._pending_dir() / ("0" * 32 + ".json")
        damaged.write_text("malformed original")
        damaged.chmod(0o600)
        recipient = dict(self.recipient, session_id="other")
        with mock.patch("builtins.print") as diagnostic:
            ordinary = peer_message.prepare_peer_message("healthy ordinary", self.sender, recipient)
            deferred = peer_message.prepare_peer_message("healthy deferred", self.sender, recipient, defer=True)
        self.assertEqual(sum(call.args == ("peer-pending-invalid ref=" + "0" * 32,)
                             for call in diagnostic.call_args_list), 1)
        self.assertEqual(peer_message.deliver_pending_codex("0" * 32)["status"], "unsupported")
        self.assertTrue(ordinary[0].startswith("healthy ordinary"))
        self.assertEqual([r["ref"] for r in peer_message.pending_messages(recipient)], [deferred[1]])
        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
        preserved = list((damaged.parent.parent / "quarantine").rglob(damaged.name))
        self.assertEqual(len(preserved), 1)
        self.assertEqual(preserved[0].read_text(), "malformed original")
        self.assertFalse(damaged.exists())
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")

    def legacy_shell_pending(self, recipient, sender=None):
        sender = sender if sender is not None else {"harness": "unknown", "session_id": "", "name": None}
        text, ref = peer_message.prepare_peer_message("external notification", sender, recipient, defer=True)
        path = peer_message._pending_path(ref)
        row = json.loads(path.read_text())
        # Exact format left by the old writer; no mutation of the transfer seal.
        row.update(state="unverified", receipt="peer-endpoint-unverified")
        peer_message._save_pending(row)
        return text, ref

    def test_legacy_shell_sender_is_delivered_and_received_once_on_each_harness(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                recipient = dict(self.recipient, harness=harness)
                text, ref = self.legacy_shell_pending(recipient)
                path = peer_message._pending_path(ref)
                original = path.read_bytes()
                errors = io.StringIO()
                with contextlib.redirect_stderr(errors):
                    for _ in range(2):
                        self.assertEqual([r["ref"] for r in peer_message.pending_messages(recipient)], [ref])
                self.assertEqual(errors.getvalue(), "")
                self.assertEqual(path.read_bytes(), original)  # Read compatibility is not a repair write.
                self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
                parsed = peer_message.parse_peer_trailer(text, recipient, include_ref=True)
                self.assertIsNone(parsed["session_id"])
                self.assertEqual(parsed["transfer_ref"], ref)
                peer_message.receive_peer_message(text, dict(recipient, session_id="foreign"))
                peer_message.receive_peer_message("changed " + text, recipient)
                self.assertEqual(path.read_bytes(), original)
                peer_message.receive_peer_message(text, recipient)
                notice = self._ledger_file("").read_bytes()
                peer_message.receive_peer_message(text, recipient)
                self.assertEqual(self._ledger_file("").read_bytes(), notice)
                row = peer_message._read_pending(ref)
                self.assertEqual(row["state"], "received")
                self.assertIsNone(row["text"])
                self.assertEqual(row["from"], {"harness": "unknown", "session_id": "", "name": None})

    def test_new_shell_sender_uses_normal_pending_for_null_and_empty_forms(self):
        for sender in ({"harness": "unknown", "session_id": ""},
                       {"harness": None, "session_id": None}):
            for harness in ("claude", "codex", "opencode"):
                with self.subTest(sender=sender, harness=harness):
                    recipient = dict(self.recipient, harness=harness)
                    text, ref = peer_message.prepare_peer_message("shell notification", sender, recipient, defer=True)
                    self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
                    self.assertEqual(peer_message.parse_peer_trailer(text, recipient, include_ref=True)["transfer_ref"], ref)

    def test_claude_native_context_delivery_receives_exact_ref(self):
        recipient = dict(self.recipient, harness="claude")
        text, ref = self.legacy_shell_pending(recipient)
        stream = io.StringIO()
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream,
                                       native_delivery=True)
        context = json.loads(stream.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context, text)
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")
        self.assertEqual(peer_message._read_pending(ref)["receipt"], "exact-peer-ref")
        self.assertIsNone(peer_message._read_pending(ref)["text"])
        # A subsequent duplicate hook sees no pending row and cannot rewrite it.
        duplicate = io.StringIO()
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=duplicate,
                                       native_delivery=True)
        self.assertEqual(duplicate.getvalue(), "")
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")

    def test_claude_cli_context_output_and_same_sid_callback_stay_unreceived(self):
        recipient = dict(self.recipient, harness="claude")
        text, ref = self.legacy_shell_pending(recipient)
        stream = io.StringIO()
        peer_message.emit_peer_context(recipient, stream=stream)
        context = json.loads(stream.getvalue())["context"]
        self.assertEqual(context, text)
        self.assertEqual(peer_message._read_pending(ref)["state"], "queued")
        self.assertEqual(peer_message._read_pending(ref)["receipt"], "context-emitted")
        peer_message.receive_peer_message("ordinary next user prompt", recipient)
        self.assertEqual(peer_message._read_pending(ref)["state"], "queued")
        self.assertEqual(peer_message._read_pending(ref)["text"], text)

    def test_retained_hook_context_row_recovers_only_through_native_boundary(self):
        recipient = dict(self.recipient, harness="claude")
        text, ref = self.legacy_shell_pending(recipient)
        with peer_message.pending_lock(ref):
            row = peer_message._read_pending(ref)
            peer_message._save_pending(dict(row, state="queued", receipt="hook-context-emitted"))
        ordinary = io.StringIO()
        peer_message.emit_peer_context(recipient, stream=ordinary)
        self.assertEqual(peer_message._read_pending(ref)["state"], "queued")
        self.assertEqual(peer_message._read_pending(ref)["receipt"], "hook-context-emitted")
        native = io.StringIO()
        peer_message.emit_peer_context(recipient, "PostToolUse", stream=native,
                                       native_delivery=True)
        self.assertEqual(json.loads(native.getvalue())["hookSpecificOutput"]["additionalContext"], text)
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")
        self.assertEqual(peer_message._read_pending(ref)["receipt"], "exact-peer-ref")

    def terminal_hook_message(self, recipient, body, reason):
        from peer_obligations import ObligationStore

        text, ref = peer_message.prepare_peer_message(body, self.sender, recipient, defer=True)
        row = peer_message._read_pending(ref)
        store = ObligationStore()
        identity = {"server": "default", **recipient}
        duty = store.create("message-" + ref, "message", identity,
            {"ref": ref, "body_digest": row["body_sha256"], "from": row["from"], "to": row["to"]})
        if reason == "delay-original-settled":
            duty = store.update_message_checkpoint(
                duty["id"], expected_revision=duty["revision"], state="complete",
                delivery="not-required", cleanup="complete", observation={"reason": reason})
        else:
            evidence = {"kind": reason, "server": "default", **recipient, "lifetime": "ended"}
            with mock.patch.object(sys, "path", [str(_HERE.parent / "tools"), *sys.path]), \
                 mock.patch("fleet.collectors.steward.session_liveness", return_value="ended"), \
                 mock.patch("dispatch_seat_handover._chain_end",
                            return_value=(recipient["session_id"], "self")):
                duty = store.cancel_message_delivery(
                    duty["id"], expected_revision=duty["revision"], ref=ref,
                    body_digest=row["body_sha256"], identity=identity, message=row, evidence=evidence)
            self.assertEqual(duty["state"], "cancelled")
        self.assertTrue(store.message_delivery_terminal(row))
        return text, ref, duty

    def test_native_hook_delivers_only_ended_duty_for_its_own_session(self):
        from peer_obligations import ObligationStore

        for harness, event in (("claude", "UserPromptSubmit"), ("opencode", "PostToolUse")):
            with self.subTest(harness=harness):
                recipient = {"harness": harness, "session_id": "resumed-session"}
                other = dict(recipient, session_id="different-session")
                settled = [self.terminal_hook_message(recipient, reason, reason)
                           for reason in ("request-withdrawn", "delay-original-settled")]
                settled.append(self.terminal_hook_message(other, "different recipient",
                                                          "recipient-session-ended"))
                text, ref, duty = self.terminal_hook_message(recipient, "resumed delivery",
                                                            "recipient-session-ended")
                stream = io.StringIO()
                peer_message.emit_peer_context(recipient, stream=stream)
                self.assertEqual(stream.getvalue(), "")
                self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
                peer_message.emit_peer_context(recipient, event, stream=stream, native_delivery=True)
                output = stream.getvalue()
                self.assertTrue(output, "the same session's hook did not carry its pending message")
                self.assertEqual(json.loads(output)["hookSpecificOutput"]["additionalContext"], text)
                self.assertEqual(peer_message._read_pending(ref)["receipt"], "exact-peer-ref")
                store = ObligationStore()
                finished = store.get(duty["id"])
                self.assertEqual((finished["state"], finished["result"], finished["delivery"]),
                                 ("complete", "received", "acknowledged"))
                self.assertEqual(finished["observation"]["receiver_receipt"]["ref"], ref)
                self.assertEqual(finished["observation"]["terminal_evidence"],
                                 duty["observation"]["terminal_evidence"])
                for _, terminal_ref, terminal_duty in settled:
                    self.assertEqual(peer_message._read_pending(terminal_ref)["state"], "pending")
                    self.assertEqual(store.get(terminal_duty["id"]), terminal_duty)
                repeat = io.StringIO()
                peer_message.emit_peer_context(recipient, event, stream=repeat, native_delivery=True)
                self.assertEqual(repeat.getvalue(), "")
                self.assertEqual(store.get(duty["id"]), finished)

    def test_claude_native_hook_keeps_order_behind_ended_duty_with_live_claim(self):
        recipient = {"harness": "claude", "session_id": "resumed-session"}
        first_text, first_ref, _ = self.terminal_hook_message(
            recipient, "first pending message", "recipient-session-ended")
        second_text, second_ref = peer_message.prepare_peer_message(
            "later pending message", self.sender, recipient, defer=True)
        first = peer_message._read_pending(first_ref)
        from dispatch_contract import process_start_ticks
        peer_message._save_pending(dict(first, rpc_claim={
            "pid": os.getpid(), "start": process_start_ticks(os.getpid()),
            "token": "0" * 32, "recipient": peer_message._rpc_claim_recipient(recipient),
            "receipt": "hook-context-inflight",
        }))
        stream = io.StringIO()
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream, native_delivery=True)
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(peer_message._read_pending(second_ref)["state"], "pending")

        peer_message._save_pending(first)
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream, native_delivery=True)
        self.assertEqual(json.loads(stream.getvalue())["hookSpecificOutput"]["additionalContext"],
                         "\n\n".join((first_text, second_text)))

    def test_failed_claude_native_flush_keeps_ambiguous_claim_unreceived(self):
        class PartialFlush:
            def __init__(self):
                self.data = ""
            def write(self, value):
                self.data += value
            def flush(self):
                raise OSError("simulated partial native output")

        recipient = dict(self.recipient, harness="claude")
        text, ref = self.legacy_shell_pending(recipient)
        stream = PartialFlush()
        with self.assertRaisesRegex(OSError, "partial native output"):
            peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream,
                                           native_delivery=True)
        row = peer_message._read_pending(ref)
        self.assertEqual(row["state"], "unverified")
        self.assertEqual(row["receipt"], "hook-context-inflight")
        self.assertTrue(row["rpc_claim"])
        self.assertEqual(row["text"], text)
        before = stream.data
        retry = io.StringIO()
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=retry,
                                       native_delivery=True)
        self.assertEqual(retry.getvalue(), "")
        self.assertEqual(stream.data, before)

    def test_claude_hook_recovers_a_dead_reservation_before_begin_write(self):
        recipient = dict(self.recipient, harness="claude")
        text, ref = self.legacy_shell_pending(recipient)
        with mock.patch.object(peer_message, "begin_pending_write",
                               side_effect=SystemExit("fixture killed after reserve")):
            with self.assertRaisesRegex(SystemExit, "killed after reserve"):
                peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=io.StringIO(),
                                               native_delivery=True)
        reserved = peer_message._read_pending(ref)
        self.assertEqual((reserved["state"], reserved["text"]), ("pending", text))
        # Model process death after reservation; the normal hook sender must
        # take over the still-pending claim and cross begin-write once.
        peer_message._save_pending(dict(reserved, rpc_claim={**reserved["rpc_claim"],
                                                              "pid": 99999999, "start": "1"}))
        stream = io.StringIO()
        with mock.patch("dispatch_contract.process_identity_disposition",
                        side_effect=("dead", "live")):
            peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream,
                                           native_delivery=True)
        self.assertEqual(json.loads(stream.getvalue())["hookSpecificOutput"]["additionalContext"], text)
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"], row["text"]),
                         ("received", "exact-peer-ref", None))

    def test_claude_prompt_that_cannot_carry_a_pending_row_says_why_on_it(self):
        # 12-11: a person's prompt did not carry a held answer and nothing said why. The row now
        # keeps the boundary's reason; the next boundary still carries it once it can.
        recipient = dict(self.recipient, harness="claude")
        text, ref = self.legacy_shell_pending(recipient)
        reserved = peer_message.reserve_pending_herdr(ref, recipient, receipt="session-shell-inflight")
        self.assertTrue(reserved)  # a courier's inject in flight (this live process)
        held = io.StringIO()
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=held, native_delivery=True)
        self.assertEqual(held.getvalue(), "")
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["prompt_miss"]["reason"]), ("pending", "claimed"))
        self.assertTrue(peer_message.release_pending_herdr_claim(reserved))
        with mock.patch.object(peer_message, "_registered_submission_current", return_value=False):
            peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=io.StringIO(),
                                           native_delivery=True)
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["prompt_miss"]["reason"], row["rpc_claim"]),
                         ("pending", "not-current", None))
        stream = io.StringIO()
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream, native_delivery=True)
        self.assertEqual(json.loads(stream.getvalue())["hookSpecificOutput"]["additionalContext"], text)
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")

    def test_a_row_keeps_the_moment_it_was_handed_over(self):
        # Review A of #2297: "a prompt since the hand-over" is judged from the hand-over itself, not
        # from when the row was made; every writer goes through `_save_pending`.
        recipient = dict(self.recipient, harness="claude")
        _text, ref = peer_message.prepare_peer_message("hand-over moment", self.sender, recipient, defer=True)
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        self.assertNotIn("handed_over_at", peer_message._read_pending(ref))
        reserved = peer_message.reserve_pending_herdr(ref, recipient, receipt="session-shell-inflight")
        self.assertNotIn("handed_over_at", peer_message._read_pending(ref))   # a reservation is no hand-over
        before = time.time()
        writing = peer_message.begin_pending_write(reserved, recipient=recipient, receipt="session-shell-inflight")
        stamped = peer_message._read_pending(ref)["handed_over_at"]
        self.assertTrue(writing and before <= stamped <= time.time())
        self.assertTrue(peer_message.release_unstarted_pending_write(writing, receipt="session-shell-not-started"))
        self.assertNotIn("handed_over_at", peer_message._read_pending(ref))   # nothing was written after all
        again = peer_message.reserve_pending_herdr(ref, recipient, receipt="session-shell-inflight")
        writing = peer_message.begin_pending_write(again, recipient=recipient, receipt="session-shell-inflight")
        first = peer_message._read_pending(ref)["handed_over_at"]
        time.sleep(0.01)
        self.assertTrue(peer_message.mark_pending_prompt_queued(ref, writing["rpc_claim"]))
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["handed_over_at"]), ("queued", first))   # later writes keep it

    def test_pending_hold_keeps_what_the_refusal_read(self):
        recipient = dict(self.recipient, harness="claude")
        _text, ref = self.legacy_shell_pending(recipient)
        detail = {"step": "inject", "state": "idle", "empty": True, "refused": "paste-mode", "other": "dropped"}
        self.assertTrue(peer_message.note_pending_hold(ref, "unobserved", detail))
        held = peer_message._read_pending(ref)["held"]
        self.assertEqual({key: held[key] for key in ("reason", "step", "state", "empty", "refused")},
                         {"reason": "unobserved", "step": "inject", "state": "idle", "empty": True,
                          "refused": "paste-mode"})
        self.assertNotIn("other", held)
        at = held["at"]
        self.assertTrue(peer_message.note_pending_hold(ref, "unobserved", detail))
        self.assertEqual(peer_message._read_pending(ref)["held"]["at"], at)  # unchanged: not rewritten
        self.assertTrue(peer_message.note_pending_hold(ref, "form", {"step": "status", "state": "idle", "empty": False}))
        self.assertEqual(peer_message._read_pending(ref)["held"]["reason"], "form")
        self.assertNotIn("refused", peer_message._read_pending(ref)["held"])
        self.assertTrue(peer_message.note_pending_hold(ref, ""))
        self.assertNotIn("held", peer_message._read_pending(ref))

    def hook_rows_with_stale_front(self, recipient, live_count, stale_count=3, *, extra_notice=False):
        # A registered runtime notice and an ordinary peer have different
        # delivery contracts. Only the latter participates in sender order.
        # The recipient is still current. Only submission eligibility changes.
        current = mock.patch("peer_obligations.ordinary_notice_transfer_is_current", return_value=True)
        current.start()
        self.addCleanup(current.stop)
        refs = []
        for number in range(stale_count + live_count):
            sender = self.sender
            options = {}
            if number < stale_count + int(extra_notice):
                sender = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
                duty = f"run-notice-{number:032x}"
                delivery = f"delivery-{number:064x}"
                carrier = "claude-parent-runtime" if recipient["harness"] == "claude" else "opencode-turn"
                options = dict(refs=[duty, delivery], producer_binding={
                    "schema": peer_message._RUNTIME_NOTICE_SCHEMA, "jobs": str(self.jobs_path),
                    "duty_id": duty, "delivery_id": delivery, "carrier": carrier,
                    "recipient": recipient, "receipt_digest": "b" * 64,
                    "route_id": "rt-test", "route_node": "notice"})
            _, ref = peer_message.prepare_peer_message("peer body %d" % number, sender, recipient,
                                                        defer=True, **options)
            refs.append(ref)
        return refs[:stale_count], refs[stale_count:]

    def hook_boundary(self, recipient, stale, event="UserPromptSubmit"):
        stream = io.StringIO()
        with mock.patch("peer_obligations.registered_submission_current",
                        side_effect=lambda row, original_body=None: row["ref"] not in stale):
            peer_message.emit_peer_context(recipient, event, stream=stream, native_delivery=True)
        output = stream.getvalue()
        return json.loads(output)["hookSpecificOutput"]["additionalContext"] if output else ""

    def test_hook_row_behind_stale_rows_is_delivered(self):
        # Both body boundaries share the loop: Claude's prompt hook and OpenCode's post-tool hook.
        for harness, event in (("claude", "UserPromptSubmit"), ("opencode", "PostToolUse")):
            with self.subTest(harness=harness):
                recipient = dict(self.recipient, harness=harness, session_id="recipient-" + harness)
                stale, live = self.hook_rows_with_stale_front(recipient, 1)
                texts = {ref: peer_message._read_pending(ref)["text"] for ref in stale + live}
                before = {ref: peer_message._pending_path(ref).read_bytes() for ref in stale}
                saved = []
                real_save = peer_message._save_pending
                with mock.patch.object(peer_message, "_save_pending", side_effect=lambda row: (
                        saved.append(row["ref"]), real_save(row))[1]):
                    context = self.hook_boundary(recipient, set(stale), event)
                self.assertEqual(context, texts[live[0]])
                self.assertEqual(peer_message._read_pending(live[0])["state"], "received")
                for ref in stale:
                    self.assertNotIn(texts[ref], context)
                    self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
                    # A stale row is neither reserved nor released, so a boundary does not rewrite it.
                    self.assertNotIn(ref, saved)
                    self.assertEqual(peer_message._pending_path(ref).read_bytes(), before[ref])

    def test_hook_limit_counts_only_rows_it_delivers(self):
        recipient = dict(self.recipient, harness="claude")
        stale, live = self.hook_rows_with_stale_front(recipient, 5)
        texts = {ref: peer_message._read_pending(ref)["text"] for ref in stale + live}
        first = self.hook_boundary(recipient, set(stale))
        self.assertEqual(first, "\n\n".join(texts[ref] for ref in live[:3]))
        self.assertEqual([peer_message._read_pending(ref)["state"] for ref in live],
                         ["received"] * 3 + ["pending"] * 2)
        second = self.hook_boundary(recipient, set(stale))
        self.assertEqual(second, "\n\n".join(texts[ref] for ref in live[3:]))
        self.assertEqual([peer_message._read_pending(ref)["state"] for ref in live], ["received"] * 5)
        self.assertEqual(self.hook_boundary(recipient, set(stale)), "")
        for ref in stale:
            row = peer_message._read_pending(ref)
            self.assertEqual((row["state"], row.get("rpc_claim")), ("pending", None))

    def test_opencode_post_tool_hook_keeps_acceptance_order_over_filename_order(self):
        # R12: messages stack in acceptance order. Filenames are ref hashes, so
        # descending refs make filename order the reverse of acceptance order;
        # the three-claim PostToolUse boundary must still take the oldest first.
        recipient = dict(self.recipient, harness="opencode", session_id="recipient-opencode")
        counter = itertools.count()

        def descending(nbytes):
            return "%0*x" % (2 * nbytes, 0xFFFFFF - next(counter))

        with mock.patch("secrets.token_hex", side_effect=descending):
            stale, live = self.hook_rows_with_stale_front(recipient, 4)
        self.assertEqual(sorted(live), list(reversed(live)))
        texts = {ref: peer_message._read_pending(ref)["text"] for ref in stale + live}
        first = self.hook_boundary(recipient, set(stale), "PostToolUse")
        self.assertEqual(first, "\n\n".join(texts[ref] for ref in live[:3]))
        self.assertEqual([peer_message._read_pending(ref)["state"] for ref in live],
                         ["received"] * 3 + ["pending"])
        second = self.hook_boundary(recipient, set(stale), "PostToolUse")
        self.assertEqual(second, texts[live[3]])
        self.assertEqual([peer_message._read_pending(ref)["state"] for ref in live], ["received"] * 4)
        self.assertEqual(self.hook_boundary(recipient, set(stale), "PostToolUse"), "")
        # A round does not rewrite or re-claim the stale rows it skipped.
        self.assertEqual([peer_message._read_pending(ref)["state"] for ref in stale], ["pending"] * 3)

    def fake_clock(self):
        """This module's ``time`` with a clock only its own sleeps move."""
        class Clock:
            now = 100.0

            def __getattr__(self, name):
                return getattr(time, name)

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds

        clock = Clock()
        patcher = mock.patch.object(peer_message, "time", clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        return clock

    def test_receiver_stops_waiting_for_a_held_row_at_its_limit(self):
        text, ref = self.pending()
        clock = self.fake_clock()
        for wait_until, waited in ((None, peer_message._RECEIVE_LOCK_WAIT_S), (0.5, 0.5), (60.0,
                                   peer_message._RECEIVE_LOCK_WAIT_S), (-1.0, 0.0)):
            with self.subTest(wait_until=wait_until), peer_message.pending_lock(ref):
                started = clock.now
                with self.assertRaises(BlockingIOError):
                    peer_message.receive_peer_message(
                        text, self.recipient, wait_until=None if wait_until is None else started + wait_until)
                self.assertAlmostEqual(clock.now - started, waited, delta=0.02)
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")

    def test_opencode_boundary_receives_the_other_rows_beside_a_held_one_before_it_is_killed(self):
        # The plugin kills this child 2.5 s after spawn, and claims may last until its deadline.
        recipient = dict(self.recipient, harness="opencode", session_id="recipient-opencode")
        _stale, live = self.hook_rows_with_stale_front(recipient, 3, stale_count=0)
        clock = self.fake_clock()
        spawned, deadline = clock.now, clock.now + peer_message._CONTEXT_CLI_BUDGET_S
        with contextlib.ExitStack() as held:
            class Output(io.StringIO):
                def flush(self):
                    super().flush()
                    clock.now = deadline
                    held.enter_context(peer_message.pending_lock(live[0]))

            output = Output()
            peer_message.emit_peer_context(recipient, "PostToolUse", stream=output, native_delivery=True,
                                           deadline=deadline)
        self.assertIn("peer body 0", output.getvalue())
        self.assertLessEqual(clock.now - spawned, 2.1)
        self.assertEqual([peer_message._read_pending(ref)["state"] for ref in live],
                         ["unverified", "received", "received"])

    def test_hook_row_whose_check_raises_stays_pending_and_the_boundary_goes_on(self):
        # A resume notice whose observation is unknown makes the check raise; the boundary
        # must still deliver the rows behind it instead of failing as a whole.
        recipient = dict(self.recipient, harness="claude")
        stale, (unknown, live) = self.hook_rows_with_stale_front(recipient, 2, extra_notice=True)
        text = peer_message._read_pending(live)["text"]

        def current(row, original_body=None):
            if row["ref"] == unknown:
                raise ValueError("resume-observation-unknown")
            return row["ref"] not in stale

        stream = io.StringIO()
        with mock.patch("peer_obligations.registered_submission_current", side_effect=current):
            peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream,
                                           native_delivery=True)
        context = json.loads(stream.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context, text)
        self.assertEqual(peer_message._read_pending(live)["state"], "received")
        row = peer_message._read_pending(unknown)
        self.assertEqual((row["state"], row.get("rpc_claim")), ("pending", None))

    def test_skipping_a_claim_does_not_bypass_claude_sender_order(self):
        recipient = dict(self.recipient, harness="claude")
        _, (first, second) = self.hook_rows_with_stale_front(recipient, 2, stale_count=0)
        messages = [peer_message._read_pending(ref)["text"] for ref in (first, second)]
        self.assertEqual(self.hook_boundary(recipient, {first}), "")
        self.assertEqual(peer_message._read_pending(second)["state"], "pending")
        self.assertEqual(self.hook_boundary(recipient, set()), "\n\n".join(messages))

    def test_claude_hook_still_drops_a_row_that_goes_stale_after_its_reservation(self):
        recipient = dict(self.recipient, harness="claude")
        _stale, (ref,) = self.hook_rows_with_stale_front(recipient, 1, stale_count=0, extra_notice=True)
        stream = io.StringIO()
        # Current while unreserved, stale once this hook holds the reservation: the write refuses it.
        with mock.patch("peer_obligations.registered_submission_current",
                        side_effect=lambda row, original_body=None: not row.get("rpc_claim")):
            peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream,
                                           native_delivery=True)
        self.assertEqual(stream.getvalue(), "")
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row.get("rpc_claim"), row["receipt"]),
                         ("pending", None, "delivery-reservation-released"))

    def test_claude_native_context_rejects_wrong_target_and_corrupt_body(self):
        recipient = dict(self.recipient, harness="claude")
        text, ref = self.legacy_shell_pending(recipient)
        wrong_target = io.StringIO()
        peer_message.emit_peer_context(
            dict(recipient, session_id="sid-other"), "UserPromptSubmit",
            stream=wrong_target, native_delivery=True)
        self.assertEqual(wrong_target.getvalue(), "")
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")

        path = peer_message._pending_path(ref)
        row = json.loads(path.read_text(encoding="utf-8"))
        row["text"] = row["text"].replace("external notification", "forged notification")
        path.write_text(json.dumps(row), encoding="utf-8")
        stream = io.StringIO()
        peer_message.emit_peer_context(recipient, "UserPromptSubmit", stream=stream,
                                       native_delivery=True)
        self.assertEqual(stream.getvalue(), "")
        self.assertFalse(peer_message._peer_notice_exists(ref, recipient))
        quarantined = list((peer_message._pending_dir().parent / "quarantine").glob(f"*/{ref}.json"))
        self.assertEqual(len(quarantined), 1)

    def test_codex_queue_uses_native_consumption_evidence(self):
        import codex_queue_delivery as queue
        text, ref = self.legacy_shell_pending(self.recipient)
        with mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}) as send:
            self.assertEqual(peer_message.deliver_pending_codex(ref)["status"], "queued")
            self.assertTrue(send.call_args.kwargs["allow_add"])
        with mock.patch.object(queue, "send_at_least_once", return_value={"status": "consumed"}) as send:
            self.assertEqual(peer_message.deliver_pending_codex(ref)["status"], "received")
            self.assertFalse(send.call_args.kwargs["allow_add"])
        self.assertIsNone(peer_message._read_pending(ref)["text"])

    def test_unknown_sender_does_not_reset_ambiguous_send_or_invent_recipient(self):
        _text, ref = self.legacy_shell_pending(self.recipient)
        row = json.loads(peer_message._pending_path(ref).read_text())
        for receipt in ("herdr-delivery-inflight", "native-queue-inflight", "context-api-inflight"):
            peer_message._save_pending(dict(row, receipt=receipt))
            self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
            self.assertIsNone(peer_message.claim_pending_herdr(ref, self.recipient))
        peer_message._save_pending(dict(row, actual_message_id="accepted"))
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        peer_message._save_pending(dict(row, rpc_claim={"token": "inflight"}))
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        for recipient in ({"harness": "claude", "session_id": None},
                          {"harness": None, "session_id": None}):
            _text, missing = self.legacy_shell_pending(recipient)
            self.assertEqual(peer_message._read_pending(missing)["state"], "unverified")
            self.assertEqual(peer_message.pending_messages(recipient), [])

    def test_unknown_sender_compatibility_still_checks_binding_and_body(self):
        _text, ref = self.legacy_shell_pending(self.recipient)
        original = peer_message._pending_path(ref).read_bytes()
        for changed in ({"from": {"harness": "unknown", "session_id": "forged"}},
                        {"to": dict(self.recipient, session_id="foreign")}, {"text": "tampered"}):
            row = json.loads(original)
            row.update(changed)
            peer_message._save_pending(row)
            with self.assertRaisesRegex(ValueError, "peer-pending-(binding|body)-invalid"):
                peer_message._read_pending(ref)

    def test_quarantine_preserves_symlink_without_touching_its_target(self):
        outside = self.tmp_root / "outside"
        outside.write_bytes(b"unrelated bytes")
        damaged = peer_message._pending_dir() / ("0" * 32 + ".json")
        damaged.symlink_to(outside)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            for _ in range(2):
                self.assertEqual(list(peer_message._pending_rows()), [])
        self.assertEqual(errors.getvalue().count("peer-pending-invalid"), 1)
        preserved = list((damaged.parent.parent / "quarantine").rglob(damaged.name))
        self.assertEqual(len(preserved), 1)
        self.assertTrue(preserved[0].is_symlink())
        self.assertEqual(preserved[0].readlink(), outside)
        self.assertEqual(outside.read_bytes(), b"unrelated bytes")

    def test_quarantine_leaves_a_valid_successor_in_place(self):
        _text, ref = self.pending()
        path = peer_message._pending_path(ref)
        original = path.read_bytes()
        path.write_text("malformed")
        old = path.lstat()
        replacement = path.with_name(".replacement")
        replacement.write_bytes(original)
        replacement.chmod(0o600)
        os.replace(replacement, path)
        self.assertFalse(peer_message._quarantine_pending(path, old))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual([r["ref"] for r in peer_message.pending_messages(self.recipient)], [ref])

    def test_locked_transfer_is_readable_on_the_next_callback(self):
        _text, ref = self.legacy_shell_pending(self.recipient)
        path = peer_message._pending_path(ref)
        original = path.read_bytes()
        errors = io.StringIO()
        with peer_message._transfer_path(ref).open() as seal, contextlib.redirect_stderr(errors):
            fcntl.flock(seal.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(peer_message.pending_messages(self.recipient), [])
            self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), original)
        with contextlib.redirect_stderr(errors):
            self.assertEqual([r["ref"] for r in peer_message.pending_messages(self.recipient)], [ref])
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(path.read_bytes(), original)

    def test_temporary_read_failure_does_not_quarantine_a_healthy_row(self):
        _text, ref = self.pending()
        path = peer_message._pending_path(ref)
        original = path.read_bytes()
        errors = io.StringIO()
        with mock.patch.object(peer_message, "_read_transfer_record", side_effect=OSError(errno.EIO, "temporary read")), \
                contextlib.redirect_stderr(errors):
            self.assertEqual(peer_message.pending_messages(self.recipient), [])
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual([r["ref"] for r in peer_message.pending_messages(self.recipient)], [ref])
        self.assertEqual(errors.getvalue(), "")

    def test_scan_skips_received_rows_without_verifying_them(self):
        # Delivered history piles up; verifying every row on each prompt cost seconds.
        text, received_ref = self.pending("delivered body")
        self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
        _text, open_ref = self.pending("still open body")
        real = peer_message._read_transfer_record
        with mock.patch.object(peer_message, "_read_transfer_record", side_effect=real) as reads:
            self.assertEqual([r["ref"] for r in peer_message.pending_messages(self.recipient)], [open_ref])
        self.assertEqual([c.args[0] for c in reads.call_args_list], [open_ref])
        self.assertEqual(peer_message._read_pending(received_ref)["state"], "received")

    def test_every_quarantined_row_is_diagnosed_once_in_a_batch(self):
        _text, healthy_ref = self.pending()
        originals = {}
        for index in range(4):
            ref = f"{index:032x}"
            path = peer_message._pending_dir() / (ref + ".json")
            raw = f"malformed original {index}".encode()
            path.write_bytes(raw)
            path.chmod(0o600)
            originals[ref] = raw
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            for _ in range(2):
                self.assertEqual([r["ref"] for r in peer_message.pending_messages(self.recipient)], [healthy_ref])
        quarantine = peer_message._pending_dir().parent / "quarantine"
        self.assertEqual(len(list(quarantine.rglob("*.json"))), 4)
        for ref, raw in originals.items():
            self.assertEqual(errors.getvalue().count(f"peer-pending-invalid ref={ref}\n"), 1)
            self.assertEqual(next(quarantine.rglob(ref + ".json")).read_bytes(), raw)

    def test_acceptance_stays_queued_and_disables_restart_and_ambiguous_retry(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        with mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}) as send:
            result = peer_message.deliver_pending_codex(ref)
        self.assertEqual(result["status"], "queued")
        self.assertEqual(peer_message._read_pending(ref)["text"], text)
        self.assertFalse(self._ledger_file("sender").exists())
        self.assertEqual(send.call_args.kwargs["client_message_id"], "delivery-peer-" + ref)
        for field in ("allow_restart", "retry_ambiguous"):
            self.assertFalse(send.call_args.kwargs[field])

    def test_ambiguous_add_preserves_payload_and_next_attempt_is_observation_only(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        with mock.patch.object(queue, "send_at_least_once", side_effect=queue.QueueDeliveryError("lost-response", ambiguous=True)):
            self.assertEqual(peer_message.deliver_pending_codex(ref)["status"], "unverified")
        self.assertEqual(peer_message._read_pending(ref)["text"], text)
        with mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}) as send:
            peer_message.deliver_pending_codex(ref)
        self.assertFalse(send.call_args.kwargs["allow_add"])

    def test_queue_runtime_access_loss_keeps_envelope_and_requests_context_fallback(self):
        import codex_queue_delivery as queue
        body = "[steer] queued original\n" + "long detail " * 260 + "\nDo not run; final condition: preserve phase"
        text, ref = self.pending(body)
        transfer_before = peer_message._read_transfer_record(ref)
        digest_before = transfer_before["body_sha256"]
        with mock.patch.object(peer_message, "_codex_model_read_access", return_value=False), \
             mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}) as send:
            result = peer_message.deliver_pending_codex(ref)
        self.assertEqual(result["status"], "queued")
        self.assertEqual(send.call_args.kwargs["message"], text)
        row = peer_message._read_pending(ref)
        self.assertTrue(row["reference_context_fallback"])
        self.assertEqual(row["text"], text)
        self.assertEqual(row["body_sha256"], digest_before)
        transfer_after = peer_message._read_transfer_record(ref)
        self.assertEqual(transfer_after, transfer_before)
        context = peer_message.receiver_guidance(text, self.recipient)
        self.assertIn(body, context)
        self.assertIn("Do not act on the bounded preview", context)
        self.assertIn("final condition: preserve phase", context)

    def test_exact_native_history_ack_once_after_queued_and_replay(self):
        import codex_queue_delivery as queue
        _text, ref = self.pending()
        with mock.patch.object(queue, "send_at_least_once", return_value={"status": "consumed"}) as send, \
                mock.patch.object(peer_message, "_ack_registered_delivery",
                                  wraps=peer_message._ack_registered_delivery) as repair_ack:
            self.assertEqual(peer_message.deliver_pending_codex(ref)["status"], "received")
            original = self._ledger_file("sender").read_bytes()
            self.assertEqual(peer_message.deliver_pending_codex(ref)["status"], "received")
            self.assertEqual(send.call_count, 1)
            self.assertEqual(repair_ack.call_count, 2)
        self.assertEqual(self._ledger_file("sender").read_bytes(), original)

    def test_actual_native_observer_to_pending_delivery_ack_and_replay(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        self.install_native_observation(ref, text)
        with mock.patch.object(queue, "_rpc") as rpc:
            result = peer_message.deliver_pending_codex(ref)
            replay = peer_message.deliver_pending_codex(ref)
        self.assertEqual(result, {"status": "received", "reason": "exact-native-history"})
        self.assertEqual(replay["status"], "received")
        self.assertEqual(rpc.call_count, 0)
        row = peer_message._read_pending(ref)
        self.assertEqual(row["state"], "received")
        self.assertIsNone(row["text"])
        records = [json.loads(line) for line in self._ledger_file("sender").read_text().splitlines()]
        self.assertEqual(sum(ref in record.get("refs", []) for record in records), 1)

    def test_unknown_new_pending_queues_once_then_only_observes(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        calls = []

        def rpc(_path, method, _params, *, timeout):
            calls.append(method)
            if method == "thread/turns/list":
                return {"data": []}
            if method == "thread/queue/list":
                return {"data": [], "nextCursor": None}
            if method == "thread/queue/add":
                return {"queuedSubmission": {"id": "native-item"}}
            self.fail(f"unexpected native RPC: {method}")

        with mock.patch.object(queue, "_rpc", side_effect=rpc):
            first = peer_message.deliver_pending_codex(ref)
            second = peer_message.deliver_pending_codex(ref)
        self.assertEqual(first["status"], "queued")
        self.assertEqual(second["status"], "unverified")
        self.assertEqual(calls, ["thread/queue/list", "thread/turns/list", "thread/queue/add", "thread/queue/list"])
        row = peer_message._read_pending(ref)
        self.assertEqual(row["state"], "unverified")
        self.assertEqual(row["receipt"], "native-queue-accepted")
        self.assertEqual(row["text"], text)
        self.assertFalse(self._ledger_file("sender").exists())

    def test_json5_observation_unknown_uses_exact_claimed_add_once_without_ack(self):
        import codex_queue_delivery as queue
        text, ref = self.pending("json5 parser disagreement")
        client_id = "delivery-peer-" + ref
        item_json = ("{type: 'userMessage', clientId: '" + client_id
                     + "', content: [{type: 'text', text: 'json5 parser disagreement', "
                     + "text_elements: []}]}")
        self.install_native_observation(ref, text, item_json=item_json)
        calls = []

        def rpc(_path, method, params, *, timeout):
            calls.append((method, params))
            if method == "thread/turns/list":
                return {"data": []}
            if method == "thread/queue/list":
                return {"data": [], "nextCursor": None}
            if method == "thread/queue/add":
                self.assertEqual(params["threadId"], self.recipient["session_id"])
                self.assertEqual(params["clientUserMessageId"], client_id)
                row = peer_message._read_pending(ref)
                self.assertEqual(row["state"], "unverified")
                self.assertEqual(row["receipt"], "native-queue-inflight")
                claim = row.get("rpc_claim")
                self.assertIsInstance(claim, dict)
                self.assertEqual(claim.get("pid"), os.getpid())
                self.assertTrue(claim.get("token"))
                return {"queuedSubmission": {"id": "native-item"}}
            self.fail(f"unexpected native RPC: {method}")

        with mock.patch.object(queue, "_rpc", side_effect=rpc):
            first = peer_message.deliver_pending_codex(ref)
            replay = peer_message.deliver_pending_codex(ref)

        self.assertEqual(first["status"], "queued")
        self.assertEqual(replay["status"], "unverified")
        self.assertEqual([method for method, _params in calls],
                         ["thread/queue/list", "thread/turns/list", "thread/queue/add", "thread/queue/list"])
        self.assertTrue(all(params["threadId"] == self.recipient["session_id"]
                            for _method, params in calls))
        add_params = next(params for method, params in calls if method == "thread/queue/add")
        self.assertEqual(add_params["input"], [{"type": "text", "text": text}])
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        self.assertEqual(peer_message._read_pending(ref)["text"], text)
        self.assertFalse(self._ledger_file("sender").exists())

    def test_actual_observer_path_reclaims_dead_claim_and_preserves_live_claim_boundary(self):
        import codex_queue_delivery as queue
        from dispatch_contract import process_start_ticks
        _text, ref = self.pending()
        old_claim = {"token": "old-token", "pid": os.getpid(),
                     "start": process_start_ticks(os.getpid())}
        with peer_message.pending_lock(ref):
            peer_message._save_pending(dict(peer_message._read_pending(ref), rpc_claim=old_claim))
        calls = []

        def rpc(_path, method, _params, *, timeout):
            calls.append(method)
            if method == "thread/turns/list":
                return {"data": []}
            if method == "thread/queue/list":
                return {"data": [], "nextCursor": None}
            if method == "thread/queue/add":
                return {"queuedSubmission": {"id": "native-item"}}
            self.fail(f"unexpected native RPC: {method}")

        with mock.patch("dispatch_contract.process_identity_disposition", return_value="dead"), \
             mock.patch.object(queue, "_rpc", side_effect=rpc):
            result = peer_message.deliver_pending_codex(ref)
        self.assertEqual(result["status"], "queued")
        self.assertEqual(calls, ["thread/queue/list", "thread/turns/list", "thread/queue/add"])
        self.assertEqual(peer_message._read_pending(ref)["state"], "queued")

    def test_actual_observer_publish_failure_keeps_attempt_unverified_without_readd(self):
        import codex_queue_delivery as queue
        _text, ref = self.pending("accepted then unpublishable")
        calls = []

        def rpc(_path, method, _params, *, timeout):
            calls.append(method)
            if method == "thread/turns/list":
                return {"data": []}
            if method == "thread/queue/list":
                return {"data": [], "nextCursor": None}
            if method == "thread/queue/add":
                return {"queuedSubmission": {"id": "native-item"}}
            self.fail(f"unexpected native RPC: {method}")

        save_pending = peer_message._save_pending

        def fail_queued_publish(row):
            if row["state"] == "queued":
                raise OSError("fixture-publish-failure")
            save_pending(row)

        with mock.patch.object(queue, "_rpc", side_effect=rpc), \
             mock.patch.object(peer_message, "_save_pending", side_effect=fail_queued_publish):
            with self.assertRaisesRegex(OSError, "fixture-publish-failure"):
                peer_message.deliver_pending_codex(ref)
        after_failure = peer_message._read_pending(ref)
        self.assertEqual(after_failure["state"], "unverified")
        self.assertIsInstance(after_failure.get("rpc_claim"), dict)

        with mock.patch("dispatch_contract.process_identity_disposition", return_value="dead"), \
             mock.patch.object(queue, "_rpc", side_effect=rpc):
            replay = peer_message.deliver_pending_codex(ref)
        self.assertEqual(replay["status"], "unverified")
        self.assertEqual(calls, ["thread/queue/list", "thread/turns/list", "thread/queue/add", "thread/queue/list"])
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        self.assertFalse(self._ledger_file("sender").exists())

    def test_actual_observer_concurrent_claim_other_ref_and_receiver_ack_race(self):
        import codex_queue_delivery as queue
        text, ref = self.pending("first exact peer body")
        _other_text, other_ref = self.pending("second independent peer body")
        entered, release = threading.Event(), threading.Event()
        calls = []
        results = []

        def rpc(_path, method, params, *, timeout):
            client_id = params.get("clientUserMessageId")
            calls.append((method, client_id))
            if method == "thread/turns/list":
                return {"data": []}
            if method == "thread/queue/list":
                return {"data": [], "nextCursor": None}
            if method == "thread/queue/add":
                if client_id == "delivery-peer-" + ref:
                    entered.set()
                    self.assertTrue(release.wait(3))
                return {"queuedSubmission": {"id": "native-item-" + client_id[-4:]}}
            self.fail(f"unexpected native RPC: {method}")

        worker = threading.Thread(
            target=lambda: results.append(peer_message.deliver_pending_codex(ref)))
        with mock.patch.object(queue, "_rpc", side_effect=rpc):
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                inflight = peer_message.deliver_pending_codex(ref)
                other = peer_message.deliver_pending_codex(other_ref)
                self.assertEqual(inflight["reason"], "peer-native-inflight")
                self.assertEqual(other["status"], "queued")
                self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 0)
            finally:
                release.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]["status"], "received")
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")
        self.assertIsNone(peer_message._read_pending(ref)["text"])
        self.assertEqual(sum(method == "thread/queue/add" for method, _ in calls), 2)

    def test_stale_or_unsupported_callback_retains_pending(self):
        _text, ref = self.pending()
        row = json.loads(peer_message._pending_path(ref).read_text())
        row["to"]["session_id"] = "stale-old-session"
        peer_message._pending_path(ref).write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError, "binding-invalid"):
            peer_message.deliver_pending_codex(ref)
        peer_message._pending_path(ref).unlink()
        text, other = peer_message.prepare_peer_message("claude pending", self.sender,
            dict(self.recipient, harness="claude"), defer=True)
        self.assertEqual(peer_message.deliver_pending_codex(other)["status"], "unsupported")
        self.assertEqual(peer_message._read_pending(other)["text"], text)

    def test_render_failure_keeps_unverified_claim_and_cannot_claim_twice(self):
        _text, ref = self.pending()
        args = peer_message.argparse.Namespace(to_harness="codex", to_session_id="recipient", claim=ref, queued=None)
        with mock.patch("builtins.print", side_effect=BrokenPipeError):
            with self.assertRaises(BrokenPipeError):
                peer_message.cmd_pending(args)
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        with mock.patch("builtins.print") as output:
            self.assertEqual(peer_message.cmd_pending(args), 0)
        output.assert_called_once_with("null")

    def test_ledger_failure_or_publish_failure_does_not_fabricate_receipt_or_duplicate(self):
        text, ref = self.pending()
        with mock.patch.object(peer_message, "_record", return_value=1):
            self.assertEqual(peer_message.receive_peer_message(text, self.recipient), 1)
        self.assertEqual(peer_message._read_pending(ref)["state"], "pending")
        with mock.patch.object(peer_message, "_save_pending", side_effect=OSError("publish failed")):
            with self.assertRaises(OSError):
                peer_message.receive_peer_message(text, self.recipient)
        original = self._ledger_file("sender").read_bytes()
        peer_message.receive_peer_message(text, self.recipient)
        self.assertEqual(self._ledger_file("sender").read_bytes(), original)

    def test_crash_after_native_acceptance_cannot_repeat_add_when_history_is_lost(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        def accepted(*args, **kwargs):
            kwargs["before_add"]()
            # Simulate accepted API response followed by failed state publication.
            raise OSError("state-publish-after-acceptance")
        with mock.patch.object(queue, "send_at_least_once", side_effect=accepted):
            self.assertEqual(peer_message.deliver_pending_codex(ref)["status"], "unverified")
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        self.assertEqual(peer_message._read_pending(ref)["text"], text)
        with mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}) as send:
            peer_message.deliver_pending_codex(ref)
        self.assertFalse(send.call_args.kwargs["allow_add"])

    def test_unknown_pending_retry_reuses_original_ref_without_attaching_new_sid(self):
        unknown = {"harness": "opencode", "session_id": None, "name": "original-name"}
        text, ref = peer_message.prepare_peer_message("unknown peer", self.sender, unknown, defer=True)
        self.assertEqual(peer_message.prepare_peer_message("unknown peer", self.sender, unknown, defer=True), (text, ref))
        self.assertEqual(peer_message._read_pending(ref)["state"], "unverified")
        self.assertEqual(peer_message.pending_messages(dict(unknown, session_id="new-fork")), [])
        different = dict(unknown, name="different-name")
        self.assertNotEqual(peer_message.prepare_peer_message("unknown peer", self.sender, different, defer=True)[1], ref)

    def test_exact_retained_request_distinguishes_every_intent_input_during_outage(self):
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        unknown = {"harness": "unknown", "session_id": None, "name": "child"}
        def prepare(body="exact correction", sender=None, recipient=None, **kw):
            return peer_message.prepare_peer_message(body, sender or self.sender, recipient or exact,
                defer=True, original_target=kw.pop("original_target", "child"),
                server=kw.pop("server", "selected"), refs=kw.pop("refs", ["request"]), **kw)
        original = prepare()
        before = peer_message._read_pending(original[1])
        for recipient in (unknown, exact, dict(exact, session_id="current-namesake")):
            self.assertEqual(prepare(recipient=recipient), original)
        self.assertEqual(prepare(recipient=dict(unknown, name="w1:pX"), original_target="w1:pX"), original)
        self.assertEqual(peer_message._read_pending(original[1]), before)
        self.assertEqual(prepare(original_target="[3e]"), original)
        unknown = dict(unknown, name="[3e]")
        self.assertEqual(prepare(recipient=unknown, original_target="[3e]"), original)
        before = peer_message._read_pending(original[1])
        variants = ({"body": "different"}, {"refs": ["different"]}, {"server": "ambient"},
                    {"sender": dict(self.sender, session_id="other")}, {"with_trailer": False},
                    {"producer_binding": {"different": "producer"}},
                    {"handoff": {"card_id": "other-card"}})
        # A different producer is a different intent. Producer admission itself
        # is tested separately; this test isolates retained preparation matching.
        with mock.patch.object(peer_message, "_valid_runtime_producer_binding", return_value=True):
            for kwargs in variants:
                with self.subTest(kwargs=kwargs):
                    self.assertNotEqual(prepare(recipient=unknown, original_target="[3e]", **kwargs)[1], original[1])
        other_address = {"harness": "unknown", "session_id": None, "name": "unrelated"}
        self.assertNotEqual(prepare(recipient=other_address, original_target="unrelated")[1], original[1])
        self.assertEqual(peer_message._read_pending(original[1]), before)

    def test_legacy_exact_reuse_requires_recorded_endpoint_and_reliable_address_evidence(self):
        import peer_obligations
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        unknown = {"harness": "unknown", "session_id": None, "name": "child"}
        store = peer_obligations.ObligationStore()
        for evidence in ("duty", "row-and-duty", "pane", "tag", "none", "name-only", "wrong-server",
                         "wrong-digest", "wrong-recipient", "wrong-identity", "wrong-sender", "wrong-refs"):
            with self.subTest(evidence=evidence):
                body = "legacy exact " + evidence
                text, ref = peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                    **({"server": "selected"} if evidence in ("row-and-duty", "pane", "name-only") else {}))
                original = peer_message._read_pending(ref)
                if evidence not in ("none", "name-only", "pane"):
                    identity = {"server": "selected", "pane": "w1:pX", **{k: exact[k] for k in ("harness", "session_id")}}
                    intent = {"ref": ref, "body_digest": original["body_sha256"], "from": self.sender,
                              "to": exact, "target": "w1:pX", "refs": []}
                    if evidence == "tag": intent["target"] = "[3e]"
                    if evidence == "wrong-server": identity["server"] = "ambient"
                    if evidence == "wrong-digest": intent["body_digest"] = "0" * 64
                    if evidence == "wrong-recipient": intent["to"] = dict(exact, session_id="namesake")
                    if evidence == "wrong-identity": identity["session_id"] = "namesake"
                    if evidence == "wrong-sender": intent["from"] = dict(self.sender, session_id="other")
                    if evidence == "wrong-refs": intent["refs"] = ["other"]
                    store.create("message-" + ref, "message", identity, intent)
                address = "[3e]" if evidence == "tag" else "w1:pX" if evidence == "pane" else "child"
                result = peer_message.prepare_peer_message(body, self.sender, dict(unknown, name=address),
                    defer=True, original_target=address, server="selected")
                if evidence in ("duty", "row-and-duty", "pane", "tag"):
                    self.assertEqual(result, (text, ref))
                    self.assertEqual(peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                        original_target=address, server="selected"), result)
                else:
                    self.assertNotEqual(result[1], ref)
                self.assertEqual(peer_message._read_pending(ref), original)

    def test_verified_aliases_survive_sequences_without_guessing_unseen_addresses(self):
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        unknown = {"harness": "unknown", "session_id": None, "name": "child"}
        for unresolved in (False, True):
            body = "alias history " + str(unresolved)
            def prepare(target, recipient=exact, **kw):
                return peer_message.prepare_peer_message(body, self.sender, recipient,
                    defer=True, original_target=target, server=kw.pop("server", "selected"), **kw)
            original = prepare("child", unknown if unresolved else exact)
            self.assertEqual(prepare("child"), original)
            before = peer_message._read_pending(original[1])
            wire = peer_message._transfer_path(original[1]).read_bytes()
            aliases = ["[3e]", "renamed", "w1:pMoved", "[4f]"]
            for alias in aliases:
                self.assertEqual(prepare(alias, dict(exact, name="renamed", pane_id="w1:pMoved")), original)
                for seen in aliases[:aliases.index(alias) + 1]:
                    for _ in range(2):
                        self.assertEqual(prepare(seen, dict(unknown, name=seen)), original)
            after = peer_message._read_pending(original[1])
            self.assertEqual({a["target"] for a in after["verified_addresses"]}, set(aliases))
            self.assertEqual({k: v for k, v in after.items() if k != "verified_addresses"}, before)
            self.assertEqual(peer_message._transfer_path(original[1]).read_bytes(), wire)
            # Resolution to another pin is never remembered on the old request.
            self.assertEqual(prepare("renamed", dict(exact, session_id="namesake")), original)
            self.assertEqual(peer_message._read_pending(original[1]), after)
            self.assertNotEqual(prepare("never-observed", dict(unknown, name="never-observed"))[1], original[1])
            self.assertNotEqual(prepare("[3e]", dict(unknown, name="[3e]"), server="ambient")[1], original[1])

    def test_legacy_aliases_need_recorded_endpoint_and_new_exact_observation(self):
        import peer_obligations
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        unknown = {"harness": "unknown", "session_id": None, "name": "[3e]"}
        for evidence in ("row", "duty", "none"):
            body = "legacy alias " + evidence
            original = peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                **({"server": "selected"} if evidence == "row" else {}))
            before = peer_message._read_pending(original[1])
            if evidence == "duty":
                peer_obligations.ObligationStore().create("message-" + original[1], "message",
                    {"server": "selected", **exact}, {"ref": original[1], "body_digest": before["body_sha256"],
                    "from": self.sender, "to": exact, "target": "w1:pX", "refs": []})
            # Nothing records this tag until a real exact retry uses it.
            unseen = peer_message.prepare_peer_message(body, self.sender, unknown, defer=True,
                original_target="[3e]", server="selected")
            self.assertNotEqual(unseen[1], original[1])
            self.assertEqual(peer_message._read_pending(original[1]), before)
            # Retire only this fixture's independent negative-control request.
            peer_message._pending_path(unseen[1]).unlink()
            peer_message._transfer_path(unseen[1]).unlink()
            observed = peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                original_target="[3e]", server="selected")
            if evidence == "none":
                self.assertNotEqual(observed[1], original[1])
                self.assertEqual(peer_message._read_pending(original[1]), before)
            else:
                self.assertEqual(observed, original)
                # The association itself retains its checked endpoint/pin;
                # later duty observations need not invent either fact.
                with mock.patch.object(peer_obligations.ObligationStore, "get", return_value=None):
                    self.assertEqual(peer_message.prepare_peer_message(body, self.sender, unknown,
                        defer=True, original_target="[3e]", server="selected"), original)

    def test_alias_updates_merge_fresh_submission_and_reject_changed_binding(self):
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        for mutation in ("submitted", "received", "bound", "missing", "unreadable"):
            with self.subTest(mutation=mutation):
                body = "alias CAS " + mutation
                unknown = {"harness": "unknown", "session_id": None, "name": "child"}
                text, ref = peer_message.prepare_peer_message(body, self.sender,
                    unknown if mutation == "bound" else exact, defer=True,
                    original_target="child", server="selected")
                if mutation == "bound":
                    peer_message.bind_unresolved_pending_recipient(ref, exact)
                snapshot = peer_message._read_pending(ref)
                # The scan has already observed this snapshot; another existing
                # writer changes the row before the alias writer acquires its CAS.
                if mutation == "submitted":
                    current = dict(snapshot, state="queued", rpc_claim={"token": "concurrent"},
                                   actual_message_id="native-item", receipt="native-queue-accepted")
                elif mutation == "received":
                    self.assertEqual(peer_message.receive_peer_message(text, exact), 0)
                    current = peer_message._read_pending(ref)
                    self.assertIsNone(current["text"])
                elif mutation == "bound":
                    current = dict(snapshot, bound_to=dict(exact, session_id="other"))
                else:
                    current = snapshot
                peer_message._save_pending(current)
                with mock.patch.object(peer_message, "_pending_rows", return_value=iter([snapshot])):
                    if mutation in ("missing", "unreadable"):
                        read = mock.patch.object(peer_message, "_read_pending", return_value=None,
                            side_effect=OSError("unavailable") if mutation == "unreadable" else None)
                    else:
                        read = contextlib.nullcontext()
                    with read, mock.patch.object(peer_message, "_prepare_peer_message") as publish:
                        if mutation in ("bound", "missing", "unreadable"):
                            with self.assertRaises((OSError, ValueError)):
                                peer_message.prepare_peer_message(body, self.sender, exact,
                                    defer=True, original_target="[3e]", server="selected")
                        else:
                            self.assertEqual(peer_message.prepare_peer_message(body, self.sender, exact,
                                defer=True, original_target="[3e]", server="selected"), (text, ref))
                        publish.assert_not_called()
                latest = peer_message._read_pending(ref)
                # (`handed_over_at`: the store keeps when a row first left `pending`.)
                self.assertEqual({k: v for k, v in latest.items()
                                  if k not in ("verified_addresses", "handed_over_at")}, current)

    def test_concurrent_alias_recording_and_outage_preparation_keep_every_association(self):
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        body = "alias concurrency"
        text, ref = peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
            original_target="child", server="selected")
        entered, release = threading.Event(), threading.Event()
        save = peer_message._save_pending
        errors = []
        def paused(row):
            if row.get("verified_addresses", [{}])[-1].get("target") == "[3e]":
                entered.set()
                if not release.wait(5): raise AssertionError("alias writer not released")
            return save(row)
        def prepare(alias, recipient=exact):
            return peer_message.prepare_peer_message(body, self.sender, recipient, defer=True,
                original_target=alias, server="selected")
        def first():
            try: self.assertEqual(prepare("[3e]"), (text, ref))
            except BaseException as exc: errors.append(exc)
        with mock.patch.object(peer_message, "_save_pending", side_effect=paused):
            thread = threading.Thread(target=first)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                # Different pane/native preparation key, same retained row CAS.
                with self.assertRaises(BlockingIOError):
                    prepare("renamed", dict(exact, pane_id="w1:pMoved"))
                with self.assertRaises(BlockingIOError):
                    prepare("[3e]", {"harness": "unknown", "session_id": None, "name": "[3e]"})
            finally:
                release.set(); thread.join(5)
                self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(prepare("renamed", dict(exact, pane_id="w1:pMoved")), (text, ref))
        for alias in ("[3e]", "renamed"):
            self.assertEqual(prepare(alias, {"harness": "unknown", "session_id": None, "name": alias}), (text, ref))
        self.assertEqual({a["target"] for a in peer_message._read_pending(ref)["verified_addresses"]}, {"[3e]", "renamed"})
        self.assertEqual(len(list(peer_message._pending_rows())), 1)

    def test_alias_recording_during_native_rpc_preserves_inflight_claim_and_single_add(self):
        import codex_queue_delivery as queue
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        body = "alias while native submission is inflight"
        text, ref = peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
            original_target="child", server="selected")
        entered, release = threading.Event(), threading.Event()
        adds, results, errors = [], [], []
        def rpc(_path, method, params, **_kw):
            if method == "thread/turns/list": return {"data": []}
            if method == "thread/queue/list": return {"data": [], "nextCursor": None}
            self.assertEqual(method, "thread/queue/add")
            adds.append(params)
            entered.set()
            if not release.wait(5): raise AssertionError("native add not released")
            return {"queuedSubmission": {"id": "native-item"}}
        def deliver():
            try: results.append(peer_message.deliver_pending_codex(ref))
            except BaseException as exc: errors.append(exc)
        with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value="fixture-socket"), \
             mock.patch.object(queue, "_known_consumed", return_value=None), \
             mock.patch.object(queue, "_rpc", side_effect=rpc):
            thread = threading.Thread(target=deliver)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                inflight = peer_message._read_pending(ref)
                self.assertTrue(inflight["rpc_claim"]["token"])
                self.assertEqual((inflight["state"], inflight["receipt"]), ("unverified", "native-queue-inflight"))
                for alias in ("[3e]", "renamed", "w1:pMoved"):
                    self.assertEqual(peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                        original_target=alias, server="selected"), (text, ref))
                    self.assertEqual(peer_message.prepare_peer_message(body, self.sender,
                        {"harness": "unknown", "session_id": None, "name": alias}, defer=True,
                        original_target=alias, server="selected"), (text, ref))
                latest = peer_message._read_pending(ref)
                self.assertEqual({k: v for k, v in latest.items() if k != "verified_addresses"}, inflight)
                self.assertEqual(peer_message.deliver_pending_codex(ref)["reason"], "peer-native-inflight")
            finally:
                release.set(); thread.join(5)
                self.assertFalse(thread.is_alive())
            self.assertFalse(errors, errors)
            peer_message.deliver_pending_codex(ref)
        latest = peer_message._read_pending(ref)
        self.assertEqual(len(latest["verified_addresses"]), 3)
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["clientUserMessageId"], "delivery-peer-" + ref)
        self.assertEqual(adds[0]["threadId"], exact["session_id"])
        self.assertEqual(adds[0]["input"], [{"type": "text", "text": text}])
        sys.stdout.write("peer-alias-inflight=" + json.dumps({"ref": ref, "adds": adds,
            "aliases": latest["verified_addresses"], "results": results}) + "\n")

    def test_alias_write_failure_and_interruption_never_fall_through_to_publication(self):
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        for defer, fault in ((True, "before-replace"), (False, "before-replace"),
                             (True, "after-replace"), (True, "read-unavailable")):
            with self.subTest(defer=defer, fault=fault):
                body = "alias interruption " + str(defer) + fault
                original = peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                    original_target="child", server="selected")
                wire = peer_message._transfer_path(original[1]).read_bytes()
                fsync = peer_message.os.fsync
                def fail_directory(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode): raise OSError("directory fsync interruption")
                    return fsync(fd)
                patch = (mock.patch.object(peer_message.os, "replace", side_effect=OSError("replace failed"))
                         if fault == "before-replace" else
                         mock.patch.object(peer_message.os, "fsync", side_effect=fail_directory)
                         if fault == "after-replace" else
                         mock.patch.object(peer_message, "_read_pending", side_effect=OSError("state unavailable")))
                with patch, mock.patch.object(peer_message, "_prepare_peer_message") as publish:
                    with self.assertRaises(OSError):
                        peer_message.prepare_peer_message(body, self.sender, exact, defer=defer,
                            original_target="[3e]", server="selected")
                    publish.assert_not_called()
                self.assertEqual(peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                    original_target="[3e]", server="selected"), original)
                self.assertEqual(peer_message.prepare_peer_message(body, self.sender,
                    {"harness": "unknown", "session_id": None, "name": "[3e]"}, defer=True,
                    original_target="[3e]", server="selected"), original)
                self.assertEqual(peer_message._transfer_path(original[1]).read_bytes(), wire)
                self.assertFalse(list(peer_message._pending_dir().glob(".pending-*")))

    def test_exact_outage_retry_preserves_native_rpc_submission_and_ambiguity(self):
        import codex_queue_delivery as queue
        exact = dict(self.recipient, name="child", pane_id="w1:pX")
        unknown = {"harness": "unknown", "session_id": None, "name": "child"}
        for ambiguous in (False, True):
            with self.subTest(ambiguous=ambiguous):
                body = "native exact outage " + str(ambiguous)
                text, ref = peer_message.prepare_peer_message(body, self.sender, exact, defer=True,
                    original_target="child", server="selected")
                calls, adds = [], []
                def rpc(_path, method, params, **kw):
                    calls.append(method)
                    self.assertEqual(params["threadId"], exact["session_id"])
                    if method == "thread/turns/list": return {"data": []}
                    if method == "thread/queue/list": return {"data": [], "nextCursor": None}
                    if method == "thread/queue/add":
                        adds.append(params)
                        if ambiguous: raise queue.QueueDeliveryError("queue-websocket-timeout", ambiguous=True)
                        return {"queuedSubmission": {"id": "exact-native-item"}}
                    self.fail(method)
                with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value="fixture-socket"), \
                     mock.patch.object(queue, "_known_consumed", return_value=None), \
                     mock.patch.object(queue, "_rpc", side_effect=rpc):
                    peer_message.deliver_pending_codex(ref)
                    submitted = peer_message._read_pending(ref)
                    for _ in range(3):
                        for recipient in (unknown, exact):
                            self.assertEqual(peer_message.prepare_peer_message(body, self.sender, recipient,
                                defer=True, original_target="child", server="selected"), (text, ref))
                            self.assertEqual(peer_message._read_pending(ref), submitted)
                        peer_message.deliver_pending_codex(ref)
                        submitted = peer_message._read_pending(ref)
                self.assertEqual(len(adds), 1)
                self.assertEqual(adds[0]["clientUserMessageId"], "delivery-peer-" + ref)
                self.assertEqual(adds[0]["input"], [{"type": "text", "text": text}])
                self.assertEqual(len([r for r in peer_message._pending_rows() if r["ref"] == ref]), 1)
                sys.stdout.write("peer-retained-rpc=" + json.dumps({"ambiguous": ambiguous, "ref": ref,
                    "methods": calls, "adds": adds, "submission_state": submitted["state"]}) + "\n")

    def test_unresolved_preparation_reuses_only_the_same_original_endpoint_and_intent(self):
        import peer_obligations
        unknown = {"harness": "unknown", "session_id": None, "name": "child"}
        exact = {"harness": "codex", "session_id": "native", "name": "child", "pane_id": "w1:pX"}
        def prepare(body="correction", sender=None, recipient=None, **kwargs):
            return peer_message.prepare_peer_message(body, sender or self.sender, recipient or unknown,
                defer=True, original_target="child", server=kwargs.pop("server", "selected"),
                refs=kwargs.pop("refs", ["request"]), **kwargs)
        original = prepare()
        self.assertEqual(prepare(), original)
        self.assertEqual(prepare(recipient=exact), original)
        self.assertEqual(prepare(), original)
        for kwargs in ({"body": "different"}, {"refs": ["other"]}, {"server": "ambient"},
                       {"sender": dict(self.sender, session_id="other")}, {"with_trailer": False}):
            with self.subTest(kwargs=kwargs):
                self.assertNotEqual(prepare(**kwargs)[1], original[1])
        # Legacy rows use the endpoint already recorded by their message duty.
        _, legacy = peer_message.prepare_peer_message("legacy", self.sender, unknown, defer=True)
        self.assertNotEqual(prepare("legacy", refs=[], server="default")[1], legacy)
        self.assertIsNone(peer_message._read_pending(legacy).get("bound_to"))
        peer_obligations.ObligationStore().create("message-" + legacy, "message", {"server": "selected"},
            {"ref": legacy, "body_digest": peer_message._read_pending(legacy)["body_sha256"],
             "target": "child", "from": self.sender, "to": unknown})
        self.assertEqual(prepare("legacy", refs=[])[1], legacy)
        self.assertNotEqual(prepare("legacy", refs=[], server="ambient")[1], legacy)

    def test_unresolved_ambiguous_or_conflicting_intents_stay_unsent_on_exact_retry(self):
        unknown = {"harness": "unknown", "session_id": None, "name": "child"}
        exact = {"harness": "codex", "session_id": "native", "name": "child"}
        for receipt in ("target-name-ambiguous", "target-identity-changed", "submission-ambiguous"):
            with self.subTest(receipt=receipt):
                args = (receipt, self.sender)
                text, ref = peer_message.prepare_peer_message(*args, unknown, defer=True,
                    receipt=receipt, original_target="child", server="selected")
                for recipient in (unknown, exact):
                    self.assertEqual(peer_message.prepare_peer_message(*args, recipient, defer=True,
                        original_target="child", server="selected"), (text, ref))
                self.assertIsNone(peer_message._read_pending(ref).get("bound_to"))
                self.assertEqual(peer_message._read_pending(ref)["receipt"], receipt)

    def test_concurrent_unresolved_and_exact_preparations_share_the_original_address_lock(self):
        self._concurrent_address_preparations(start_exact=False)
        self._concurrent_address_preparations(start_exact=True)

    def _concurrent_address_preparations(self, *, start_exact):
        unknown = {"harness": "unknown", "session_id": None, "name": "child"}
        exact = {"harness": "codex", "session_id": "native", "name": "child"}
        body = "concurrent original " + str(start_exact)
        initial_count = len(list(peer_message._pending_rows()))
        entered, release = threading.Event(), threading.Event()
        original_prepare = peer_message._prepare_peer_message
        results, errors = [], []
        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("preparation not released")
            return original_prepare(*args, **kwargs)
        def prepare(recipient):
            return peer_message.prepare_peer_message(body, self.sender, recipient,
                defer=True, original_target="child", server="selected", refs=["request"])
        def first():
            try: results.append(prepare(exact if start_exact else unknown))
            except BaseException as exc: errors.append(exc)
        with mock.patch.object(peer_message, "_prepare_peer_message", side_effect=delayed):
            thread = threading.Thread(target=first)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                for recipient in (unknown, exact):
                    with self.assertRaises(BlockingIOError):
                        prepare(recipient)
            finally:
                release.set()
                thread.join(5)
                self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertEqual(prepare(unknown), results[0])
        self.assertEqual(prepare(exact), results[0])
        self.assertEqual(len(list(peer_message._pending_rows())), initial_count + 1)

    def test_concurrent_exact_aliases_still_share_the_native_preparation_lock(self):
        exact = dict(self.recipient, pane_id="w1:pX", name="child")
        entered, release = threading.Event(), threading.Event()
        original_prepare = peer_message._prepare_peer_message
        results, errors = [], []
        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(5): raise AssertionError("preparation not released")
            return original_prepare(*args, **kwargs)
        def prepare(target):
            return peer_message.prepare_peer_message("aliased original", self.sender, exact,
                defer=True, original_target=target, server="selected")
        def first():
            try: results.append(prepare("child"))
            except BaseException as exc: errors.append(exc)
        with mock.patch.object(peer_message, "_prepare_peer_message", side_effect=delayed):
            thread = threading.Thread(target=first)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(BlockingIOError): prepare("w1:pX")
            finally:
                release.set()
                thread.join(5)
                self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertEqual(prepare("w1:pX"), results[0])
        self.assertEqual(len(list(peer_message._pending_rows())), 1)

    def test_two_recipient_rpc_and_receive_race_do_not_block_or_resurrect_payload(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        entered, finish = threading.Event(), threading.Event()
        results = []
        def rpc(*args, **kwargs):
            if kwargs["client_message_id"] == "delivery-peer-" + ref:
                entered.set()
                self.assertTrue(finish.wait(3))
            return {"status": "queued"}
        with mock.patch.object(queue, "send_at_least_once", side_effect=rpc) as send:
            worker = threading.Thread(target=lambda: results.append(peer_message.deliver_pending_codex(ref)))
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(peer_message.deliver_pending_codex(ref)["reason"], "peer-native-inflight")
                other = dict(self.recipient, session_id="other-live-rpc")
                ordinary = peer_message.prepare_peer_message("ordinary peer", self.sender, other)
                deferred = peer_message.prepare_peer_message("deferred peer", self.sender, other, defer=True)
                self.assertTrue(ordinary[0].startswith("ordinary peer"))
                self.assertEqual(peer_message.deliver_pending_codex(deferred[1])["status"], "queued")
                # Actual receiver acknowledgment while the RPC is inflight wins
                # the compare-and-publish; the later queued result cannot undo it.
                peer_message.receive_peer_message(text, self.recipient)
            finally:
                finish.set(); worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(send.call_count, 2)
        self.assertEqual(results[0]["status"], "received")
        self.assertIsNone(peer_message._read_pending(ref)["text"])

    def test_changed_claim_after_rpc_is_not_overwritten(self):
        import codex_queue_delivery as queue
        text, ref = self.pending()
        def changed(*args, **kwargs):
            with peer_message.pending_lock(ref):
                row = peer_message._read_pending(ref)
                peer_message._save_pending(dict(row, rpc_claim=dict(row["rpc_claim"], token="different")))
            return {"status": "queued"}
        with mock.patch.object(queue, "send_at_least_once", side_effect=changed):
            self.assertEqual(peer_message.deliver_pending_codex(ref)["reason"], "peer-claim-changed-after-rpc")
        row = peer_message._read_pending(ref)
        self.assertEqual(row["rpc_claim"]["token"], "different")
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["text"], text)


    def test_v2_pending_rotates_receipts_without_hiding_new_sends(self):
        # A busy history can leave any number of accepted messages outside
        # the returned context. All started rows still need a turn.
        started = [dict(ref=f"{i:032x}", created=i, state="queued" if i % 2 else "unverified")
                   for i in range(13)]
        new = [dict(ref=f"{i:032x}", created=100 - i, state="pending") for i in range(20, 27)]
        rows = started + new
        after, seen = "", set()
        for _ in range(4):
            window = peer_message._v2_pending_window(rows, after, "")
            self.assertEqual(len(window), 5)
            self.assertEqual(window[-1]["ref"], new[-1]["ref"])
            self.assertEqual(len({r["ref"] for r in window}), 5)
            seen.update(r["ref"] for r in window[:-1])
            after = window[-2]["ref"]
        self.assertEqual(seen, {r["ref"] for r in started})
        # Each pending row can be reached behind a stable ambiguous prefix.
        after = ""
        for candidate in reversed(new):
            window = peer_message._v2_pending_window(rows, "", after)
            self.assertEqual(window[-1]["ref"], candidate["ref"])
            after = window[-1]["v2_prefix"]
        self.assertEqual(peer_message._v2_pending_window(rows, "", after)[-1]["ref"], new[-1]["ref"])
        self.assertEqual(peer_message._v2_pending_window(started[1:], started[0]["ref"], ""), started[1:6])
        first = peer_message._v2_pending_window(new, "", "")
        self.assertEqual([r["ref"] for r in first], [r["ref"] for r in reversed(new)][:5])
        self.assertTrue(all("v2_prefix" not in row for row in rows))

    def test_v2_pending_restarts_if_an_earlier_held_row_returns(self):
        a, b, c, d = [dict(state="pending", created=n, ref=f"{n:032x}") for n in range(4)]
        window = peer_message._v2_pending_window
        through_c = window([a, c, d], "", "")[1]["v2_prefix"]
        self.assertEqual(window([a, c, d], "", through_c)[0]["ref"], d["ref"])
        restored = window([a, b, c, d], "", through_c)
        self.assertEqual([r["ref"] for r in restored], [r["ref"] for r in (a, b, c, d)])

    def test_v2_pending_rechecks_a_header_fixed_after_listing(self):
        a, b, c = [dict(state="pending", created=n, text=f"message {n}", ref=f"{n:032x}")
                   for n in range(3)]
        rows = [a, b, c]
        window = peer_message._v2_pending_window
        through_b = window(rows, "", "")[1]["v2_prefix"]
        self.assertEqual(window(rows, "", through_b)[0]["ref"], c["ref"])
        # The first reservation fixes the delay header. Releasing it can
        # leave a pending row with the same ref and different send text.
        b["delay_header"] = "delayed message\n"
        self.assertEqual([r["ref"] for r in window(rows, "", through_b)], [r["ref"] for r in rows])

    def test_v2_window_is_opt_in_and_keeps_a_send_behind_five_receipts(self):
        target = {"harness": "opencode", "session_id": "ses_window"}
        sender = {"harness": "codex", "session_id": "0100000a-0000-7000-8000-000000000012"}

        def command(*extra):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = peer_message.main(["pending", "--to-harness", "opencode",
                                        "--to-session-id", target["session_id"], *extra])
            self.assertEqual(rc, 0)
            return json.loads(out.getvalue()) if out.getvalue() else None

        for n in range(6):
            peer_message.prepare_peer_message(f"window body {n}", sender, target, defer=True)
        original = [row["ref"] for row in command()]
        self.assertEqual(len(original), 5)
        for ref in original:
            saved = peer_message.reserve_pending_herdr(ref, target, receipt="opencode-prompt-inflight")
            self.assertTrue(saved)
            self.assertTrue(peer_message.begin_pending_write(
                saved, recipient=target, receipt="opencode-prompt-inflight"))
            command("--queued", ref, "--message-id", "msg_" + ref)
        self.assertEqual([r["ref"] for r in command()], original)  # V1
        before = peer_message.pending_messages(target)
        for after in ("", original[3]):
            window = command("--v2-window", after, "")
            self.assertEqual([r["state"] for r in window], ["queued"] * 4 + ["pending"])
            self.assertNotIn(window[-1]["ref"], original)
            if after:
                self.assertEqual(window[0]["ref"], original[4])
        self.assertEqual(peer_message.pending_messages(target), before)


class CodexPeerReceiptTest(_TmpRootMixin, unittest.TestCase):
    sender = PendingPeerTest.sender
    recipient = PendingPeerTest.recipient
    other_sender = {"harness": "codex", "session_id": "other-sender", "name": "other"}
    prepare_reference = PendingPeerTest.prepare_reference
    pending = PendingPeerTest.pending

    def deliver(self, ref, result, **kwargs):
        import codex_queue_delivery as queue
        with mock.patch.object(queue, "send_at_least_once", return_value=result) as send:
            outcome = peer_message.deliver_pending_codex(ref, **kwargs)
        return outcome, send

    def test_receipt_rule_table(self):
        cases = [
            ({"started_after_interrupt": True}, True, "native-queue-started"),
            ({"latest_turn_status": "interrupted", "start_hold": "user-queue"}, True,
             "native-queue-held-interrupted:user-queue"),
            ({"latest_turn_status": "interrupted", "start_hold": "start-refused"}, True,
             "native-queue-held-interrupted:start-refused"),
            ({"latest_turn_status": "interrupted", "start_hold": "start-disabled"}, True,
             "native-queue-held-interrupted:start-refused"),
            ({"latest_turn_status": "interrupted"}, "draft", "native-queue-held-interrupted:draft"),
            ({"latest_turn_status": "interrupted"}, "form", "native-queue-held-interrupted:form"),
            ({"latest_turn_status": "interrupted"}, "screen-unknown",
             "native-queue-held-interrupted:screen-unknown"),
            ({"latest_turn_status": "interrupted"}, False, "native-queue-held-interrupted:screen-unknown"),
            ({"latest_turn_status": "inProgress"}, False, "native-queue-behind-active-turn"),
            ({"latest_turn_status": "completed"}, True, "native-queue-accepted"),
            ({"latest_turn_status": None}, False, "native-queue-accepted"),
            ({}, True, "native-queue-accepted"),
        ]
        for index, (extra, gate, expected) in enumerate(cases):
            with self.subTest(extra=extra, gate=gate):
                result = dict(extra, status="queued")
                self.assertEqual(peer_message._codex_queue_receipt(result, gate), expected)
                _text, ref = self.pending("table %d" % index)
                outcome, send = self.deliver(ref, result, start_interrupted=gate)
                self.assertEqual((outcome["status"], outcome["reason"]), ("queued", expected))
                row = peer_message._read_pending(ref)
                self.assertEqual((row["state"], row["receipt"]), ("queued", expected))
                self.assertIs(send.call_args.kwargs["allow_restart"], gate is True)

    def test_string_screen_evidence_never_allows_restart(self):
        for gate in ("draft", "form", "screen-unknown", False):
            _text, ref = self.pending("gate " + str(gate))
            _outcome, send = self.deliver(ref, {"status": "queued"}, start_interrupted=gate)
            self.assertIs(send.call_args.kwargs["allow_restart"], False)

    def test_steered_result_is_recorded_with_its_turn(self):
        _text, ref = self.pending("steer me")
        outcome, send = self.deliver(ref, {"status": "steered", "steer_turn_id": "turn-7",
                                           "latest_turn_status": "inProgress",
                                           "latest_turn_id": "turn-7"})
        self.assertEqual((outcome["status"], outcome["reason"]), ("queued", "native-steer-accepted"))
        self.assertEqual(outcome["steer_turn_id"], "turn-7")
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"], row["steer_turn_id"]),
                         ("queued", "native-steer-accepted", "turn-7"))
        self.assertTrue(send.call_args.kwargs["steer"])
        self.assertIsNone(send.call_args.kwargs["steer_turn_id"])
        # A later attempt passes the remembered turn and may not add on its own.
        _outcome, again = self.deliver(ref, {"status": "queued", "latest_turn_status": "completed",
                                             "requeued_after_lost_steer": True})
        self.assertEqual(again.call_args.kwargs["steer_turn_id"], "turn-7")
        self.assertFalse(again.call_args.kwargs["allow_add"])
        row = peer_message._read_pending(ref)
        self.assertEqual(row["receipt"], "native-queue-accepted")
        self.assertNotIn("steer_turn_id", row)

    def test_fixed_keyword_contract(self):
        _text, ref = self.pending("kwargs")
        _outcome, send = self.deliver(ref, {"status": "queued"})
        kwargs = send.call_args.kwargs
        self.assertTrue(kwargs["owned_queue_only_restart"])
        self.assertTrue(kwargs["observe_turn"])
        self.assertTrue(kwargs["require_message_match"])
        self.assertFalse(kwargs["retry_ambiguous"])
        self.assertTrue(kwargs["allow_add"])
        self.assertTrue(callable(kwargs["before_steer"]))

    def test_steer_target_rule_follows_the_stored_row(self):
        self.assertTrue(peer_message._codex_steer_eligible({"text": "ordinary", "from": {"harness": "codex"}}))
        self.assertTrue(peer_message._codex_steer_eligible({"text": "[steer] go", "from": {}}))
        envelope = "Long peer message (9000 UTF-8 bytes). Preview only; do not act on it:\n%s\nRead"
        for row in (
            {"text": "[handoff] card", "from": {}}, {"text": "  [gate] relay", "from": {}},
            {"text": "x", "from": {}, "handoff": {"a": 1}}, {"text": "x", "from": {}, "no_trailer": True},
            {"text": "x", "from": {}, "producer_binding": {"schema": "s"}},
            {"text": "x", "from": {}, "dispatch_notice": {"a": 1}},
            {"text": "x", "from": {}, "dispatch_notices": []},
            {"text": "x", "from": {"harness": "runtime"}}, {"text": 7, "from": {}}, None,
            {"text": envelope % "[gate] x", "from": {}, "body_ref": {"a": 1}},
            {"text": envelope % "(empty first line)", "from": {}, "body_ref": {"a": 1}},
            {"text": "Long peer message", "from": {}, "body_ref": {"a": 1}},
        ):
            with self.subTest(row=row):
                self.assertFalse(peer_message._codex_steer_eligible(row))
        self.assertTrue(peer_message._codex_steer_eligible(
            {"text": envelope % "[steer] x", "from": {}, "body_ref": {"a": 1}}))

    def test_real_rows_choose_steer_by_message_kind(self):
        long_tail = "\n" + "long detail " * 260
        cases = [("plain note", True), ("[steer] adjust", True), ("[handoff] card", False),
                 ("[gate] relay", False), ("[gate] relay" + long_tail, False),
                 ("[steer] long" + long_tail, True)]
        for body, expected in cases:
            with self.subTest(body=body[:20] + str(len(body))):
                _text, ref = self.pending(body)
                _outcome, send = self.deliver(ref, {"status": "queued"})
                self.assertIs(send.call_args.kwargs["steer"], expected)
        _text, ref = self.pending("no trailer body", with_trailer=False)
        _outcome, send = self.deliver(ref, {"status": "queued"})
        self.assertFalse(send.call_args.kwargs["steer"])

    def test_before_steer_and_before_add_store_the_honest_inflight_state(self):
        import codex_queue_delivery as queue
        _text, ref = self.pending("hooks")
        seen = {}

        def fake(*_args, **kwargs):
            kwargs["before_steer"]("turn-9")
            seen["steer"] = dict(peer_message._read_pending(ref))
            kwargs["before_add"]()
            seen["add"] = dict(peer_message._read_pending(ref))
            return {"status": "queued"}
        with mock.patch.object(queue, "send_at_least_once", side_effect=fake):
            peer_message.deliver_pending_codex(ref)
        self.assertEqual((seen["steer"]["state"], seen["steer"]["receipt"], seen["steer"]["steer_turn_id"]),
                         ("unverified", "native-steer-inflight", "turn-9"))
        self.assertEqual((seen["add"]["state"], seen["add"]["receipt"]),
                         ("unverified", "native-queue-inflight"))
        self.assertNotIn("steer_turn_id", seen["add"])

    def test_ambiguous_steer_stays_unverified_and_remembers_the_turn(self):
        import codex_queue_delivery as queue

        def fake(*_args, **kwargs):
            kwargs["before_steer"]("turn-3")
            raise queue.QueueDeliveryError("lost", ambiguous=True)
        _text, ref = self.pending("ambiguous steer")
        with mock.patch.object(queue, "send_at_least_once", side_effect=fake):
            outcome = peer_message.deliver_pending_codex(ref)
        self.assertEqual(outcome["status"], "unverified")
        row = peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"], row["steer_turn_id"]),
                         ("unverified", "native-steer-inflight", "turn-3"))
        _outcome, again = self.deliver(ref, {"status": "steered", "steer_turn_id": "turn-3"})
        self.assertEqual(again.call_args.kwargs["steer_turn_id"], "turn-3")
        self.assertFalse(again.call_args.kwargs["allow_add"])

    def test_claim_change_blocks_the_steer_write(self):
        import codex_queue_delivery as queue
        _text, ref = self.pending("claim moved")

        def fake(*_args, **kwargs):
            with peer_message.pending_lock(ref):
                row = peer_message._read_pending(ref)
                peer_message._save_pending(dict(row, rpc_claim=dict(row["rpc_claim"], token="other")))
            with self.assertRaisesRegex(queue.QueueDeliveryError, "peer-claim-changed-before-steer"):
                kwargs["before_steer"]("turn-1")
            return {"status": "queued"}
        with mock.patch.object(queue, "send_at_least_once", side_effect=fake):
            peer_message.deliver_pending_codex(ref)

    # prior same-sender rows are delivered first
    def queued_row(self, body, created, *, sender=None, receipt="native-queue-accepted", **changes):
        _text, ref = self.pending(body, sender=sender) if sender else self.pending(body)
        with peer_message.pending_lock(ref):
            row = peer_message._read_pending(ref)
            peer_message._save_pending(dict(row, state="queued", receipt=receipt,
                                            created=created, **changes))
        return ref

    def run_with_prior(self, rows, new_body="newest", gate=False, fail=()):
        import codex_queue_delivery as queue
        base = 1_000_000.0
        refs = {name: self.queued_row(body, base + offset, **kw)
                for name, (body, offset, kw) in rows.items()}
        _text, new_ref = self.pending(new_body)
        with peer_message.pending_lock(new_ref):
            peer_message._save_pending(dict(peer_message._read_pending(new_ref), created=base + 100))
        order = []

        def fake(*_args, **kwargs):
            order.append((kwargs["client_message_id"], kwargs["allow_restart"]))
            if kwargs["client_message_id"] in {"delivery-peer-" + refs[name] for name in fail}:
                raise OSError("fixture-failure")
            return {"status": "steered", "steer_turn_id": "turn-1"}
        with mock.patch.object(queue, "send_at_least_once", side_effect=fake):
            outcome = peer_message.deliver_pending_codex(new_ref, start_interrupted=gate)
        return refs, new_ref, order, outcome

    def test_older_same_sender_rows_are_delivered_oldest_first_and_others_untouched(self):
        refs, new_ref, order, outcome = self.run_with_prior({
            "second": ("older two", 2, {}), "first": ("older one", 1, {}),
            "foreign": ("other sender", 3, {"sender": self.other_sender}),
            "handoff": ("[handoff] card", 4, {}),
            "steered": ("already steered", 5, {"receipt": "native-steer-accepted"}),
            "started": ("already started", 6, {"receipt": "native-queue-started"}),
            "later": ("later than new", 200, {}),
        })
        self.assertEqual([item[0] for item in order],
                         ["delivery-peer-" + refs["first"], "delivery-peer-" + refs["second"],
                          "delivery-peer-" + new_ref])
        self.assertEqual([item["ref"] for item in outcome["promoted"]], [refs["first"], refs["second"]])
        for name in ("foreign", "handoff", "steered", "started", "later"):
            self.assertNotEqual(peer_message._read_pending(refs[name]).get("steer_turn_id"), "turn-1")

    def test_prior_promotion_uses_current_recipient_index_without_full_scan(self):
        first = self.queued_row("first", 1_000_001.0)
        _text, new_ref = self.pending("newest")
        with peer_message.pending_lock(new_ref):
            peer_message._save_pending(dict(peer_message._read_pending(new_ref), created=1_000_100.0))
        for i in range(5):
            self.pending("unrelated %d" % i,
                         recipient={"harness": "codex", "session_id": "other-%d" % i})
        list(peer_message._pending_rows(recipient=self.recipient))  # publish the index
        root = peer_message._recipient_index_write_root()
        self.assertTrue(peer_message.read_recipient_index(root, "codex", "recipient").complete)
        with mock.patch.object(peer_message, "_raw_pending_row", wraps=peer_message._raw_pending_row) as raw, \
             mock.patch.object(peer_message, "deliver_pending_codex", return_value={"status": "queued"}):
            promoted = peer_message._promote_prior_codex_rows(new_ref, timeout=1, start_interrupted=False)
        self.assertEqual([item["ref"] for item in promoted], [first])
        raw.assert_not_called()

    def test_prior_promotion_stale_index_keeps_sender_scan_selection_and_order(self):
        second = self.queued_row("second", 1_000_002.0)
        self.queued_row("foreign", 1_000_000.0, sender=self.other_sender)
        _text, new_ref = self.pending("newest")
        with peer_message.pending_lock(new_ref):
            peer_message._save_pending(dict(peer_message._read_pending(new_ref), created=1_000_100.0))
        list(peer_message._pending_rows(recipient=self.recipient))
        with mock.patch.object(peer_message, "_update_recipient_index"):
            first = self.queued_row("first", 1_000_001.0)
        root = peer_message._recipient_index_write_root()
        self.assertFalse(peer_message.read_recipient_index(root, "codex", "recipient").complete)
        original = peer_message._pending_rows
        with mock.patch.object(peer_message, "deliver_pending_codex", return_value={"status": "queued"}), \
             mock.patch.object(peer_message, "_pending_rows", side_effect=lambda **_kw: original(sender=self.sender)):
            before = peer_message._promote_prior_codex_rows(new_ref, timeout=1, start_interrupted=False)
        with mock.patch.object(peer_message, "deliver_pending_codex", return_value={"status": "queued"}), \
             mock.patch.object(peer_message, "_indexed_pending_rows", wraps=peer_message._indexed_pending_rows) as indexed, \
             mock.patch.object(peer_message, "_raw_pending_row", wraps=peer_message._raw_pending_row) as raw:
            after = peer_message._promote_prior_codex_rows(new_ref, timeout=1, start_interrupted=False)
        indexed.assert_called_once()
        self.assertGreater(raw.call_count, 0)
        self.assertEqual(after, before)
        self.assertEqual([item["ref"] for item in after], [first, second])

    def test_prior_promotion_is_capped_and_reports_the_rest(self):
        rows = {"r%d" % i: ("older %d" % i, i, {}) for i in range(1, 7)}
        refs, new_ref, order, outcome = self.run_with_prior(rows)
        self.assertEqual(len(order), 5)
        self.assertEqual([item[0] for item in order[:4]],
                         ["delivery-peer-" + refs["r%d" % i] for i in range(1, 5)])
        self.assertEqual(outcome["promoted"][-1],
                         {"ref": None, "status": "omitted", "reason": "prior-promotion-cap:2"})

    def test_prior_promotion_receives_the_screen_evidence_and_never_blocks_the_new_row(self):
        refs, new_ref, order, outcome = self.run_with_prior(
            {"first": ("older one", 1, {})}, gate=True, fail=("first",))
        self.assertEqual(order, [("delivery-peer-" + refs["first"], True),
                                 ("delivery-peer-" + new_ref, True)])
        self.assertEqual(outcome["promoted"][0]["status"], "unverified")
        self.assertEqual(outcome["status"], "queued")

    def test_relay_row_does_not_promote_older_rows(self):
        refs, new_ref, order, outcome = self.run_with_prior(
            {"first": ("older one", 1, {})}, new_body="[handoff] relay")
        self.assertEqual([item[0] for item in order], ["delivery-peer-" + new_ref])
        self.assertNotIn("promoted", outcome)


class SealedHandoffCommandTest(_TmpRootMixin, unittest.TestCase):
    def test_command_is_sealed_and_retry_reuses_source_and_context(self):
        sender = {"harness": "claude", "session_id": "old"}
        recipient = {"harness": "codex", "session_id": "new"}
        context = {"card_id": "card", "predecessor": sender, "successor": recipient}
        for body in ("[handoff] small card", "[handoff] card\n" + "constraint\n" * 650):
            with self.subTest(bytes=len(body.encode())), mock.patch.object(
                    peer_message, "_reference_access_evidence_valid", return_value=True):
                text, ref = peer_message.prepare_peer_message(
                    body, sender, recipient, defer=True, handoff=context)
                command = peer_message.handoff_accept_command(ref)
                self.assertIn(command, text)
                self.assertIn("read", text.lower())
                row = peer_message._read_pending(ref)
                self.assertEqual(row["handoff"], context)
                self.assertEqual(peer_message._read_transfer_record(ref)["handoff"], context)
                self.assertEqual(row["body_sha256"], hashlib.sha256(text.encode()).hexdigest())
                self.assertEqual(peer_message.prepare_peer_message(
                    body, sender, recipient, defer=True, handoff=context), (text, ref))
                if len(body.encode()) > 2048:
                    self.assertLessEqual(len(text.encode()), peer_message._BODY_REFERENCE_ENVELOPE_BYTES)
                    _, raw = peer_message._read_body_payload(ref, row["body_ref"])
                    self.assertEqual(raw, body.encode())
        text, _ = peer_message.prepare_peer_message("ordinary", sender, recipient, defer=True)
        self.assertNotIn("handoff accept", text)

    def test_a_waiting_card_sealed_with_either_command_is_read_and_reused(self):
        # A card sealed with the long form may still be waiting when the writer changes; reading
        # it as unknown would quarantine it.
        sender = {"harness": "claude", "session_id": "old"}
        recipient = {"harness": "codex", "session_id": "new"}
        context = {"card_id": "card", "predecessor": sender, "successor": recipient}
        old = 'python3 "$AGENT_HOME/utilities/session_tidy.py" handoff accept '
        launcher = "hearting run session_tidy handoff accept "
        for form in (old, launcher):
            with self.subTest(form=form):
                body = "[handoff] small card sealed with " + form
                with mock.patch.object(peer_message, "handoff_accept_command", lambda ref: form + ref):
                    sealed = peer_message.prepare_peer_message(
                        body, sender, recipient, defer=True, handoff=context)
                text, ref = sealed
                self.assertIn(form + ref, text)
                self.assertEqual(peer_message._read_pending(ref)["ref"], ref)
                self.assertIn(ref, [row["ref"] for row in peer_message._pending_rows(recipient=recipient)])
                self.assertEqual(peer_message.prepare_peer_message(
                    body, sender, recipient, defer=True, handoff=context), sealed)
        text, ref = peer_message.prepare_peer_message(
            "[handoff] new card", sender, recipient, defer=True, handoff=context)
        self.assertIn("\n" + launcher + ref + "\n", text)
        self.assertNotIn("session_tidy.py", text)

    def test_unresolved_original_is_retained_and_bound_only_once_before_send(self):
        sender = {"harness": "claude", "session_id": "old"}
        original = {"harness": "unknown", "session_id": None, "name": "new peer"}
        text, ref = peer_message.prepare_peer_message("correction", sender, original, defer=True)
        recipient = {"harness": "codex", "session_id": "new", "pane_id": "w1:p1"}
        row = peer_message.bind_unresolved_pending_recipient(ref, recipient)
        self.assertEqual(row["to"], original)
        self.assertEqual(row["text"], text)
        self.assertEqual(peer_message.pending_delivery_recipient(row), recipient)
        self.assertIsNone(peer_message.bind_unresolved_pending_recipient(ref, dict(recipient, session_id="other")))
        row["state"] = "queued"
        peer_message._save_pending(row)
        self.assertIsNone(peer_message.bind_unresolved_pending_recipient(ref, recipient))


    def test_unresolved_retry_binds_and_reuses_the_original_ref_even_after_submission(self):
        sender = {"harness": "claude", "session_id": "old"}
        original = {"harness": "unknown", "session_id": None, "name": "recovering peer"}
        text, ref = peer_message.prepare_peer_message("original correction", sender, original, defer=True)
        recipient = {"harness": "codex", "session_id": "native-current", "pane_id": "w1:p1", "name": "peer"}
        retry = peer_message.prepare_peer_message("original correction", sender, recipient, defer=True,
                                                 original_target="recovering peer")
        self.assertEqual(retry, (text, ref))
        row = peer_message._read_pending(ref)
        self.assertEqual(row["to"], original)
        self.assertEqual(peer_message.pending_delivery_recipient(row)["session_id"], "native-current")
        row["state"] = "queued"
        peer_message._save_pending(row)
        self.assertEqual(peer_message.prepare_peer_message("original correction", sender, recipient, defer=True,
                            original_target="recovering peer"), (text, ref))
        self.assertEqual(len(list(peer_message._pending_dir().glob("*.json"))), 1)


def running_windows(case, starts):
    """The kernel still has the fixture's own window processes (pid -> start ticks)."""
    import peer_steward_base as base
    for name, known in (("_retire_process_record", {pid: None for pid in starts}), ("_proc_start_ticks", starts)):
        real = getattr(base, name)
        patch = mock.patch.object(base, name, side_effect=lambda pid, real=real, known=known:
                                  known[pid] if pid in known else real(pid))
        patch.start(); case.addCleanup(patch.stop)


class HandoffAcceptanceTest(_TmpRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        running_windows(self, {11: "101", 22: "202"})
        import session_tidy_runner as runner
        import session_tidy
        from types import SimpleNamespace
        self.runner = runner
        # These cases exercise acceptance after the card arrived; delivery itself
        # has its own receipt tests, and HandoffDeliveryFactTest covers the refusal.
        self.real_delivered = runner._handoff_delivered
        delivered = mock.patch.object(runner, "_handoff_delivered", return_value=True)
        delivered.start(); self.addCleanup(delivered.stop)
        self.steward = runner._handoff_steward()
        self.addCleanup(set_split, self.steward, "peer_message", self.steward.peer_message)
        set_split(self.steward, "peer_message", peer_message)
        self.sender = {"harness": "claude", "session_id": "predecessor", "name": "old"}
        self.recipient = {"harness": "codex", "session_id": "successor", "name": "new"}
        self.predecessor = {**self.sender, "pane": "w1:p1", "server": "default", "foreground": {"pid": 11, "start": "101"}}
        self.successor = {**self.recipient, "pane": "w1:p2", "server": "default", "foreground": {"pid": 22, "start": "202"}}
        self.caller = (session_tidy.Seat("pane", "seat", "w1:p2"), "codex", "successor")
        self.text, self.ref = peer_message.prepare_peer_message("[handoff] card", self.sender, self.recipient, defer=True)
        row = peer_message._read_pending(self.ref)
        row["handoff"] = {"target": "w1:p1", "predecessor": self.predecessor, "successor": self.successor,
            "requester": {"harness": "codex", "session_id": "successor", "pane": "w1:p2", "server": "default"}}
        peer_message._save_pending(row)
        self.store = self.steward.peer_obligations.ObligationStore(self.jobs_path.parent)
        def current_candidate(pane, *, expected_harness=None, expected_sid=None,
                             require_process_session=False, target_observation=None,
                             pane_info=None, **_kwargs):
            observed = target_observation or self.steward._retire_target(pane)
            state, ident = observed[:2]
            reason = observed[3] if len(observed) > 3 else None
            session_id = peer_message.usable_session_id(ident.get("session_id"))
            if (reason or ident.get("pane") != pane
                    or expected_harness and ident.get("harness") != expected_harness
                    or expected_sid and session_id != expected_sid
                    or require_process_session and not session_id):
                return None, reason or "target-identity-unverified"
            info = pane_info or {"pane_id": pane, "foreground_processes": [{"pid": 22}]}
            identity = dict(ident, session_id=session_id, server="default")
            return {"state": state, "harness": ident.get("harness"),
                    "session_id": session_id, "pane": pane, "name": ident.get("name"),
                    "_identity": identity, "_pane_info": info,
                    "_native_session_id": session_id}, None
        patches = [mock.patch.object(runner, "_handoff_steward", return_value=self.steward),
            mock.patch.object(self.steward, "_retire_target", return_value=("idle", {k:v for k,v in self.successor.items() if k not in {"foreground", "server"}}, None, None)),
            mock.patch.object(self.steward, "_prompt_current_candidate", side_effect=current_candidate),
            mock.patch.object(self.steward, "_retire_foreground", return_value=self.successor["foreground"]),
            patch_split(self.steward, "_pid_identity_ok", return_value=True),
            mock.patch.object(self.steward.peer_obligations, "ObligationStore", return_value=self.store),
            mock.patch.object(self.steward.peer_obligations, "ensure_normal_runner"),
            mock.patch.object(self.steward, "_HERDR_SESSION", None)]
        for p in patches:
            p.start(); self.addCleanup(p.stop)

    def test_current_source_context_controls_only_retirement_on_acceptance_and_duty_replay(self):
        import session_tidy as tidy
        source = tidy.session_seat(tidy.Seat("pane", "context-source", "w1:p1"), "claude", "predecessor")
        cases = {"replacement": "handoff-context-carrying", "prompt": "handoff-context-new-input",
                 "frontier-unreadable": "handoff-context-unreadable", "card-unreadable": "handoff-context-unreadable",
                 "equivalent": None, "missing": None}
        accepting = []
        for name, reason in cases.items():
            with self.subTest(name=name):
                card = tidy.write_card(source, "claude", "predecessor", "preserved original " + name, prompt_seq=0)
                frontier = tidy._prompt_seq_path(source)
                tidy.atomic_write_json(frontier, {"schema": tidy.SCHEMA, "seq": 0})
                context = dict(peer_message._read_pending(self.ref)["handoff"],
                    same_seat=True,
                    source_seat=dict(source.as_dict(), session={"harness": "claude", "sid": "predecessor"}),
                    prompt_seq=0, card_generation=card["generation"],
                    card_body_sha256=hashlib.sha256(card["body"].encode()).hexdigest())
                text, ref = peer_message.prepare_peer_message(card["body"], self.sender, self.recipient,
                    defer=True, handoff=context, refs=["context-case:" + name])
                card_path = tidy.card_json_path(source)
                original = card_path.read_bytes()
                if name == "replacement":
                    newer = tidy.write_card(source, "claude", "predecessor", "new undelivered constraints", prompt_seq=0)
                    self.assertGreater(newer["generation"], card["generation"])
                    self.assertNotIn(newer["body"], text)
                elif name == "prompt":
                    tidy.bump_prompt_seq(source, "claude", "predecessor", tidy.now_epoch())
                elif name == "frontier-unreadable":
                    frontier.write_text('{broken')
                    self.assertEqual(tidy.read_prompt_seq(source), 0)  # Compatibility API masks this damage.
                elif name == "card-unreadable":
                    card_path.write_bytes(b"\xff")
                elif name == "equivalent":
                    newer = tidy.write_card(source, "claude", "predecessor", card["body"], prompt_seq=0)
                    self.assertGreater(newer["generation"], card["generation"])
                elif name == "missing":
                    card_path.unlink()
                before_retire = len([d for d in self.store.list() if d["intent"]["kind"] == "retire"])
                line, code = self.runner.accept_handoff(ref, self.caller)
                self.assertEqual(code, 0, line)
                row = peer_message._read_pending(ref)
                self.assertTrue(row["acceptance"]["read_and_accepted"])
                reply = row["acceptance"]["reply_ref"]
                duty = next(d for d in self.store.list() if d["intent"].get("handoff_acceptance") and d["intent"]["ref"] == ref)
                if reason:
                    self.assertIn("retire=deferred", line)
                    self.assertIn(reason, line)
                    self.assertNotIn("request_id=", line)
                    self.assertNotIn("retire_id", row["acceptance"])
                    self.runner.resume_handoff_acceptance(ref, steward=self.steward)
                    self.steward._resume_message_obligation(duty, self.store)
                    pending = self.store.get(duty["id"])
                    self.assertEqual(pending["state"], "pending")
                    self.assertEqual(pending["observation"]["reason"], reason)
                    self.assertEqual(len([d for d in self.store.list() if d["intent"]["kind"] == "retire"]), before_retire)
                    card_path.write_bytes(original)
                    tidy.atomic_write_json(frontier, {"schema": tidy.SCHEMA, "seq": 0})
                    duty = pending
                else:
                    self.assertIn("retire=reserved", line)
                self.steward._resume_message_obligation(duty, self.store)
                # It goes on carrying what reaches the old window until that window has ended.
                self.assertEqual(self.store.get(duty["id"])["state"], "pending")
                accepting.append(duty["id"])
                accepted = peer_message._read_pending(ref)["acceptance"]
                self.assertEqual(accepted["reply_ref"], reply)
                self.assertTrue(accepted["retire_id"])
                self.assertEqual(peer_message._read_pending(ref)["text"], row["text"])
                self.assertEqual(peer_message._read_pending(ref)["body_sha256"], row["body_sha256"])
                self.assertEqual(self.runner.resume_handoff_acceptance(ref, steward=self.steward)["reply_ref"], reply)
        import dispatch_seat_handover as handover
        self.assertEqual(len([r for rows in handover._lineage_seats().values() for r in rows]), 1)
        retire, = [d for d in self.store.list() if d["intent"]["kind"] == "retire"]
        self.store.update(retire["id"], state="complete", result="normal-exit", cleanup="complete")
        for duty_id in accepting:
            self.steward._resume_message_obligation(self.store.get(duty_id), self.store)
            self.assertEqual(self.store.get(duty_id)["state"], "complete")

    def test_the_command_a_card_carries_runs_as_written_and_accepts(self):
        # The receiver's shell runs the card's line unchanged: `hearting` on PATH for a new card,
        # AGENT_HOME for a card sealed with the earlier long form.
        import session_tidy_runner as runner
        from peer_obligations import RUNNER_LOCK_NAME

        root = Path(__file__).resolve().parents[1]
        bin_dir = self.tmp_root / "bin"
        bin_dir.mkdir()
        (bin_dir / "hearting").symlink_to(root / "tools/install/harness.sh")
        (bin_dir / "python3").symlink_to(sys.executable)
        old = 'python3 "$AGENT_HOME/utilities/session_tidy.py" handoff accept '
        # The real command should retain its duties, without a detached courier
        # still consuming them when this fixture removes its temporary home.
        store = type(self.store)(peer_message.peer_state_root())
        self.assertTrue(store.root.is_relative_to(self.tmp_root))
        self.assertTrue(store.ensure_directory())
        lock = (store.root / RUNNER_LOCK_NAME).open("w")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cases = {"new": (peer_message.handoff_accept_command, "hearting run session_tidy handoff accept ", {}),
                 "old": (lambda ref: old + ref, old, {"AGENT_HOME": str(root)})}
        for name, (writer, prefix, extra) in cases.items():
            with self.subTest(card=name):
                sender = {"harness": "claude", "session_id": "predecessor-" + name}
                recipient = {"harness": "codex", "session_id": "successor-" + name}
                context = {"card_id": "card-" + name, "target": "w1:p1",
                           "predecessor": dict(sender, pane="w1:p1", server="default"),
                           "successor": dict(recipient), "requester": dict(recipient)}
                with mock.patch.object(peer_message, "handoff_accept_command", writer):
                    text, ref = peer_message.prepare_peer_message(
                        "[handoff] card " + name, sender, recipient, defer=True, handoff=context)
                command = text.split(peer_message._HANDOFF_INTRO, 1)[1].split("\n", 1)[0]
                self.assertEqual(command, prefix + ref)
                row = peer_message._read_pending(ref)
                row["state"] = "queued"  # handed to the successor's input
                peer_message._save_pending(row)
                env = runner.clean_env()
                env.pop("TMUX", None)
                env.update(extra, PATH=os.pathsep.join((str(bin_dir), "/usr/bin", "/bin")),
                           AGENT_DISPATCH_JOBS=str(self.jobs_path),
                           AGENT_ARTIFACT_ROOT=str(self.tmp_root / "artifacts"),
                           CODEX_THREAD_ID=recipient["session_id"])
                done = subprocess.run(["sh", "-c", command], cwd=self.tmp_root, env=env,
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("accepted=true", done.stdout)
                self.assertTrue(peer_message._read_pending(ref)["acceptance"]["read_and_accepted"])

    def legacy_reference(self, body, sender, recipient):
        evidence = {"schema": "legacy-reference-fixture", "recipient": dict(recipient)}
        with mock.patch.object(peer_message, "_reference_access_evidence_valid", return_value=True):
            return peer_message.prepare_peer_message(
                body, sender, recipient, defer=True, reference_evidence=evidence)

    def test_ordinary_sealed_message_skips_runtime_handoff_resolution(self):
        import session_tidy
        text, ref = peer_message.prepare_peer_message(
            "Please review this ordinary request", self.sender, self.recipient, defer=True)
        path = peer_message._pending_path(ref)
        before_bytes = path.read_bytes()
        before_obligations = self.store.list()
        self.assertEqual(peer_message.parse_peer_trailer(
            text, self.recipient, include_ref=True)["transfer_ref"], ref)
        self.assertNotIn("handoff", peer_message._read_pending(ref))
        self.assertNotIn("acceptance", peer_message._read_pending(ref))

        with mock.patch.object(session_tidy, "resolve_caller") as resolve, \
             mock.patch.object(self.steward, "_retire_target") as target:
            guidance = peer_message.receiver_guidance(
                text, self.recipient, cwd=str(self.tmp_root))

        # the ordinary guidance, led by the sealed sender's reply address (the trailer shows only a tag)
        self.assertTrue(guidance.endswith("\n\n" + peer_message._ordinary_receiver_guidance()))
        self.assertTrue(guidance.startswith("Sender of the message above: (peer-from: "))
        self.assertEqual(guidance.count("\n\n"), 1)
        self.assertNotIn("handoff accept", guidance)
        resolve.assert_not_called()
        target.assert_not_called()
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertNotIn("acceptance", peer_message._read_pending(ref))
        self.assertEqual(self.store.list(), before_obligations)

    def test_native_wrapper_without_exact_ref_skips_runtime_handoff_resolution(self):
        import session_tidy
        wrapped = ('<pasted_content id="native-42">\n'
                   'ordinary native notification\n</pasted_content>')
        parsed = peer_message.parse_peer_trailer(wrapped, self.recipient, include_ref=True)
        self.assertFalse(parsed and parsed.get("transfer_ref"))
        before_obligations = self.store.list()

        with mock.patch.object(session_tidy, "resolve_caller") as resolve, \
             mock.patch.object(self.steward, "_retire_target") as target:
            guidance = peer_message.receiver_guidance(
                wrapped, self.recipient, cwd=str(self.tmp_root))

        self.assertEqual(guidance, peer_message._ordinary_receiver_guidance())
        self.assertNotIn("handoff accept", guidance)
        resolve.assert_not_called()
        target.assert_not_called()
        self.assertEqual(self.store.list(), before_obligations)

    def test_receiver_guidance_command_binds_each_adapter_identity(self):
        import session_tidy
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                recipient = {"harness": harness, "session_id": harness + "-receiver", "name": "new"}
                card = "[handoff] card\n" + "referenced document and predecessor details " * 120
                text, ref = self.legacy_reference(card, self.sender, recipient)
                predecessor = {**self.predecessor}
                successor = {**recipient, "pane": "w1:p2", "server": "default",
                             "foreground": {"pid": 22, "start": "202"}}
                row = peer_message._read_pending(ref)
                row["handoff"] = {"card_id": "card-exact", "target": "w1:p1",
                    "predecessor": predecessor, "successor": successor,
                    "requester": {"harness": harness, "session_id": recipient["session_id"],
                                  "pane": "w1:p2", "server": "default"}}
                peer_message._save_pending(row)
                caller = (session_tidy.Seat("pane", "seat-" + harness, "w1:p2"),
                          harness, recipient["session_id"])
                current = {key: value for key, value in successor.items()
                           if key not in {"server", "foreground"}}
                with mock.patch.object(session_tidy, "resolve_caller", return_value=caller), \
                     mock.patch.object(self.steward, "_retire_target",
                                       return_value=("idle", current, None, None)):
                    guidance = peer_message.receiver_guidance(text, recipient, cwd=str(self.tmp_root))
                self.assertEqual(guidance.count("handoff accept "), 1)
                command = guidance.split("run exactly:\n`", 1)[1].split("`", 1)[0]
                tokens = shlex.split(command)
                self.assertEqual(tokens[:4], ["hearting", "run", "session_tidy", "handoff"])
                args = session_tidy.build_parser().parse_args(tokens[3:])
                self.assertEqual(args.command, "handoff")
                self.assertEqual(args.target, "accept")
                self.assertEqual(args.transfer_ref, ref)
                self.assertEqual(args.harness, harness)
                self.assertEqual(args.session_id, recipient["session_id"])
                self.assertEqual(args.cwd, str(self.tmp_root.resolve()))
                after = peer_message._read_pending(ref)
                self.assertNotIn("acceptance", after)
                if harness == "codex":
                    self.assertIn("Open the complete referenced file before acting", guidance)
                else:
                    self.assertIn(card, guidance)
                    self.assertIn("Do not act on the bounded preview", guidance)
                self.assertEqual(peer_message.read_peer_payload(ref)["body"], card)
        self.assertEqual(self.store.list(), [])

    def test_received_scrubbed_handoff_keeps_exact_guidance_without_accepting(self):
        import session_tidy
        peer_message.receive_peer_message(self.text, self.recipient)
        received = peer_message._read_pending(self.ref)
        self.assertEqual(received["state"], "received")
        self.assertIsNone(received["text"])
        caller = self.caller
        with mock.patch.object(session_tidy, "resolve_caller", return_value=caller):
            guidance = peer_message.receiver_guidance(self.text, self.recipient, cwd=str(self.tmp_root))
        self.assertIn(self.ref, guidance)
        self.assertIn("--harness codex --session-id successor", guidance)
        self.assertNotIn("acceptance", peer_message._read_pending(self.ref))
        self.assertEqual(self.store.list(), [])

    def test_guidance_suppresses_project_wrong_and_unverified_receivers(self):
        import session_tidy
        project_caller = (session_tidy.Seat("project", "project-seat", ""), "codex", "successor")
        with mock.patch.object(session_tidy, "resolve_caller", return_value=project_caller), \
             mock.patch.object(self.steward, "_retire_target") as target:
            guidance = peer_message.receiver_guidance(self.text, self.recipient, cwd=str(self.tmp_root))
        self.assertNotIn("handoff accept", guidance)
        target.assert_not_called()

        wrong_caller = (self.caller[0], "codex", "other-session")
        with mock.patch.object(session_tidy, "resolve_caller", return_value=wrong_caller):
            guidance = peer_message.receiver_guidance(self.text, self.recipient, cwd=str(self.tmp_root))
        self.assertNotIn("handoff accept", guidance)

        with mock.patch.object(session_tidy, "resolve_caller", return_value=self.caller), \
             patch_split(self.steward, "_pid_identity_ok", return_value=False):
            guidance = peer_message.receiver_guidance(self.text, self.recipient, cwd=str(self.tmp_root))
        self.assertNotIn("handoff accept", guidance)
        self.assertNotIn("acceptance", peer_message._read_pending(self.ref))
        self.assertEqual(self.store.list(), [])

    def test_guidance_needs_exact_sealed_ref_and_suppresses_partial_acceptance(self):
        import session_tidy
        ordinary = "Please continue from this card; [handoff] is only text."
        for text, recipient in (
            (ordinary + " (peer-from: codex [0a] tag ; ref=11111111111111111111111111111111)", self.recipient),
            (self.text, {"harness": "codex", "session_id": "foreign"}),
            (self.text, {"harness": "codex", "session_id": None}),
        ):
            guidance = peer_message.receiver_guidance(text, recipient, cwd=str(self.tmp_root))
            self.assertNotIn("handoff accept", guidance)
        self.assertNotIn("handoff accept", peer_message.receiver_guidance())

        row = peer_message._read_pending(self.ref)
        row["acceptance"] = {"read_and_accepted": True, "settled": False}
        peer_message._save_pending(row)
        with mock.patch.object(session_tidy, "resolve_caller", side_effect=AssertionError("already accepted")):
            guidance = peer_message.receiver_guidance(self.text, self.recipient, cwd=str(self.tmp_root))
        self.assertNotIn("handoff accept", guidance)
        self.assertEqual(peer_message._read_pending(self.ref)["acceptance"],
                         {"read_and_accepted": True, "settled": False})

    def test_undelivered_card_is_not_recorded_as_accepted(self):
        # M7: the accept command on a card that never reached the successor
        # records nothing; once the card is received, the same command accepts.
        with mock.patch.object(self.runner, "_handoff_delivered", self.real_delivered):
            line, code = self.runner.accept_handoff(self.ref, self.caller)
            self.assertEqual((line.splitlines()[0], code), ("accepted=false reason=handoff-not-delivered", 5))
            self.assertIn("say=The card has yet to arrive.", line)
            self.assertNotIn("acceptance", peer_message._read_pending(self.ref))
            self.assertEqual(self.store.list(), [])
            peer_message.receive_peer_message(self.text, self.recipient)
            self.assertEqual(peer_message._read_pending(self.ref)["state"], "received")
            line, code = self.runner.accept_handoff(self.ref, self.caller)
            self.assertEqual(code, 0, line)
            self.assertIn("accepted=true", line)
            self.assertTrue(peer_message._read_pending(self.ref)["acceptance"]["read_and_accepted"])

    def test_only_a_card_never_handed_over_counts_as_undelivered(self):
        # Queued, steered or in-flight cards can already be in the successor's input
        # before their receipt is confirmed (OpenCode confirms from native history).
        for row in ({"state": "queued", "receipt": "native-steer-accepted"},
                    {"state": "queued", "receipt": "context-api-accepted"},
                    {"state": "unverified", "receipt": "opencode-prompt-inflight"},
                    {"state": "received", "receipt": "exact-peer-ref"}):
            self.assertTrue(self.real_delivered(row), row)
        self.assertFalse(self.real_delivered({"state": "pending", "receipt": "native-pending"}))

    def test_receipt_never_accepts_and_explicit_acceptance_is_once_only(self):
        peer_message.receive_peer_message(self.text, self.recipient)
        self.assertNotIn("acceptance", peer_message._read_pending(self.ref))
        self.assertEqual(self.store.list(), [])
        self.runner.accept_handoff(self.ref, self.caller)
        first = peer_message._read_pending(self.ref)["acceptance"]
        reply = peer_message._read_pending(first["reply_ref"])
        peer_message.receive_peer_message(reply["text"], self.sender)
        self.runner.accept_handoff(self.ref, self.caller)
        self.assertEqual(peer_message._read_pending(self.ref)["acceptance"], first)
        self.assertEqual(len([d for d in self.store.list() if d["intent"]["kind"] == "retire"]), 1)
        self.assertEqual(self.store.get(first["retire_id"])["intent"]["requester"]["session_id"], "successor")
        self.assertEqual(peer_message._read_pending(first["reply_ref"])["state"], "received")

    def test_typed_acceptance_cuts_over_through_the_shared_writer_in_all_six_directions(self):
        import session_tidy
        import dispatch_seat_handover as handover
        original_jobs = self.jobs_path.read_bytes()
        cases = (("claude", "codex"), ("claude", "opencode"),
                 ("codex", "claude"), ("codex", "opencode"),
                 ("opencode", "claude"), ("opencode", "codex"))
        for index, (predecessor_harness, successor_harness) in enumerate(cases):
            with self.subTest(predecessor=predecessor_harness, successor=successor_harness):
                predecessor_sid = f"parent-{index}"
                successor_sid = f"successor-{index}"
                predecessor_pane = f"w1:pOld{index}"
                successor_pane = f"w1:pNew{index}"
                predecessor = {"harness": predecessor_harness, "session_id": predecessor_sid,
                    "name": "old", "pane": predecessor_pane, "server": "default",
                    "foreground": {"pid": 1100 + index, "start": str(10100 + index)}}
                successor = {"harness": successor_harness, "session_id": successor_sid,
                    "name": "new", "pane": successor_pane, "server": "default",
                    "foreground": {"pid": 2200 + index, "start": str(20200 + index)}}
                requester = {"harness": successor_harness, "session_id": successor_sid,
                    "pane": successor_pane, "server": "default"}
                attempt = f"att-handoff-{index}"
                meta = {"attempt_id": attempt, "dispatch_depth": "1", "worker_type": "owner",
                    "parent_sid": predecessor_sid, "parent_harness": predecessor_harness,
                    "route_id": f"rt-handoff-{index}", "route_hash": f"sha256:handoff-{index}",
                    "route_node": "owner"}
                original_jobs = ("now\trunning\t0\tjob\tlog\t" +
                    ",".join(f"{key}={value}" for key, value in meta.items()) + "\n").encode()
                self.jobs_path.write_bytes(original_jobs)
                sender = {key: predecessor[key] for key in ("harness", "session_id", "name")}
                recipient = {key: successor[key] for key in ("harness", "session_id", "name")}
                body = f"[handoff] card {index}"
                text, ref = peer_message.prepare_peer_message(body, sender, recipient, defer=True)
                row = peer_message._read_pending(ref)
                row.update(state="unverified", receipt="target-identity-unverified")
                row["handoff"] = {"card_id": f"card-{index}", "target": predecessor_pane,
                    "predecessor": predecessor, "successor": successor, "requester": requester}
                peer_message._save_pending(row)

                self.steward._retire_target.return_value = (
                    "idle", {key: successor[key] for key in ("harness", "session_id", "name", "pane")}, None, None)
                self.steward._retire_foreground.return_value = successor["foreground"]
                caller = (session_tidy.Seat("pane", "successor-seat", successor_pane),
                          successor_harness, successor_sid)
                self.runner.accept_handoff(ref, caller)
                self.assertEqual(handover.effective_parent(meta, self.jobs_path), successor_sid)
                self.assertTrue(handover.owns(meta, successor_sid, self.jobs_path))
                self.assertFalse(handover.owns(meta, predecessor_sid, self.jobs_path))
                self.assertEqual(self.jobs_path.read_bytes(), original_jobs)
                after = peer_message._read_pending(ref)
                self.assertEqual((after["state"], after["receipt"]),
                                 ("unverified", "target-identity-unverified"))
                self.assertTrue(after["acceptance"]["settled"])
                self.assertEqual((after["from"]["harness"], after["from"]["session_id"]),
                                 (predecessor_harness, predecessor_sid))
                self.assertEqual((after["to"]["harness"], after["to"]["session_id"]),
                                 (successor_harness, successor_sid))
                if index == 0:
                    import dispatch_pending_delivery as pending
                    delivery_root = self.tmp_root / "dispatch-delivery"
                    delivery_id = "delivery-" + "c" * 32
                    receipt = {"schema_version": 2, "state": "delivered",
                        "parent_attempt_id": attempt, "job_registry": str(self.jobs_path),
                        "delivery_classification": "attention",
                        "children": [{"attempt_id": attempt, "status": "done",
                            "readiness": "ready", "reason": "terminal-failure-or-unclosed",
                            "required_action": "inspect-done-failure", "harness": predecessor_harness,
                            "delivery_classification": "attention"}]}
                    pending.create(delivery_root, recipient_kind="codex-native-queue",
                        recipient_key=predecessor_sid, delivery_id=delivery_id,
                        session_generation="", session_generation_supported="0",
                        attempt_ids=[attempt], parent_attempt_id=attempt, route_id=meta["route_id"],
                        route_node="owner", receipt=receipt,
                        receipt_digest=pending._canonical_receipt_digest(receipt),
                        row_revisions={attempt: "original-revision"})
                    pending.claim(delivery_root, predecessor_sid, delivery_id,
                                  claim_owner="fixture-carrier", lease_seconds=30)
                    ambiguous = pending.mark_sent_ambiguous(
                        delivery_root, predecessor_sid, delivery_id,
                        claim_owner="fixture-carrier")
                    successor_seat = session_tidy._pane_seat_of(successor_pane)
                    with mock.patch.object(handover, "pane_seat", return_value=successor_seat):
                        recipients = dict(handover.storage_recipients(
                            successor_sid, {}, successor_harness))
                    allowed = recipients[predecessor_sid]
                    self.assertEqual(allowed, frozenset({attempt}))
                    self.assertTrue(handover.record_for_session(ambiguous, allowed))
                    current_delivery = pending.read(delivery_root, predecessor_sid, delivery_id)
                    for key in ("delivery_id", "recipient_digest", "receipt_digest",
                                "claim_token", "claim_owner", "lease_until_ns", "state", "acked_by"):
                        self.assertEqual(current_delivery.get(key), ambiguous.get(key))
                    self.assertEqual(current_delivery["state"], "sent-ambiguous")
                    self.assertIsNone(current_delivery.get("acked_at_ns"))

    def test_registered_parent_same_seat_holder_then_codex_acceptance_keeps_original_storage(self):
        import session_tidy
        import dispatch_seat_handover as handover
        registered = "10000099-0000-4000-8000-0000000000a8"
        intermediate = "100000aa-0000-4000-8000-0000000000b9"
        successor_sid = "01000057-0000-7000-8000-000000000065"
        parent_pane, successor_pane = "wX:pA", "wX:pB"
        meta = {"attempt_id": "att-sr-lineage", "dispatch_depth": "1", "worker_type": "owner",
                "parent_sid": registered, "parent_harness": "claude",
                "route_id": "rt-sr-lineage", "route_hash": "sha256:sr-lineage",
                "route_node": "owner"}
        original_jobs = ("now\trunning\t0\tjob\tlog\t" +
            ",".join(f"{key}={value}" for key, value in meta.items()) + "\n").encode()
        self.jobs_path.write_bytes(original_jobs)
        intermediate_seat = session_tidy._pane_seat_of(parent_pane)
        same_seat_row = handover.record_retire_handover(
            registered, "claude", intermediate, "claude", jobs=self.jobs_path,
            successor_seat=intermediate_seat)
        self.assertIsNotNone(same_seat_row)
        self.assertEqual(handover.effective_parent(meta, self.jobs_path), intermediate)

        sender = {"harness": "claude", "session_id": intermediate, "name": "sr-supervisor"}
        recipient = {"harness": "codex", "session_id": successor_sid, "name": "sr-successor"}
        predecessor = {**sender, "pane": parent_pane, "server": "default",
                       "foreground": {"pid": 92144, "start": "192144"}}
        successor = {**recipient, "pane": successor_pane, "server": "default",
                     "foreground": {"pid": 101175, "start": "101175"}}
        requester = {"harness": "codex", "session_id": successor_sid,
                     "pane": successor_pane, "server": "default"}
        text, ref = peer_message.prepare_peer_message(
            "[handoff] registered parent lineage", sender, recipient, defer=True)
        row = peer_message._read_pending(ref)
        row["handoff"] = {"card_id": "sr-card", "target": parent_pane,
            "predecessor": predecessor, "successor": successor, "requester": requester}
        row.update(state="unverified", receipt="target-identity-unverified")
        peer_message._save_pending(row)
        self.steward._retire_target.return_value = (
            "idle", {key: successor[key] for key in ("harness", "session_id", "name", "pane")}, None, None)
        self.steward._retire_foreground.return_value = successor["foreground"]
        caller = (session_tidy.Seat("pane", "sr-successor-seat", successor_pane),
                  "codex", successor_sid)
        _message, code = self.runner.accept_handoff(ref, caller)
        self.assertEqual(code, 0)
        self.assertEqual(handover.effective_parent(meta, self.jobs_path), successor_sid)
        self.assertFalse(handover.owns(meta, registered, self.jobs_path))
        self.assertFalse(handover.owns(meta, intermediate, self.jobs_path))
        self.assertTrue(handover.owns(meta, successor_sid, self.jobs_path))
        self.assertEqual(self.jobs_path.read_bytes(), original_jobs)
        current = peer_message._read_pending(ref)
        self.assertEqual((current["from"]["session_id"], current["to"]["session_id"]),
                         (intermediate, successor_sid))
        self.assertEqual(current["state"], "unverified")
        successor_seat = session_tidy._pane_seat_of(successor_pane)
        with mock.patch.object(handover, "pane_seat", return_value=successor_seat):
            storage = dict(handover.storage_recipients(successor_sid, {}, "codex"))
        self.assertEqual(storage[registered], frozenset({meta["attempt_id"]}))

    def test_acceptance_crash_and_legacy_settled_row_replay_the_same_cutover(self):
        import dispatch_seat_handover as handover
        meta = {"attempt_id": "att-accepted-crash", "dispatch_depth": "1", "worker_type": "owner",
                "parent_sid": "predecessor", "parent_harness": "claude",
                "route_id": "rt-accepted-crash", "route_hash": "sha256:accepted-crash",
                "route_node": "owner"}
        original_jobs = ("now\trunning\t0\tjob\tlog\t" +
            ",".join(f"{key}={value}" for key, value in meta.items()) + "\n").encode()
        self.jobs_path.write_bytes(original_jobs)
        writer = handover.record_retire_handover
        with mock.patch.object(handover, "record_retire_handover",
                               side_effect=OSError("ledger write interrupted")):
            with self.assertRaises(OSError):
                self.runner.accept_handoff(self.ref, self.caller)
        accepted = peer_message._read_pending(self.ref)
        self.assertTrue(accepted["acceptance"]["read_and_accepted"])
        self.assertFalse(accepted["acceptance"].get("settled", False))
        self.assertEqual(handover.effective_parent(meta, self.jobs_path), "predecessor")

        # A release that marked the old typed acceptance settled before its
        # ledger write is repaired by the same retained acceptance duty.
        accepted["acceptance"]["settled"] = True
        peer_message._save_pending(accepted)
        duty = next(item for item in self.store.list()
                    if item["intent"].get("handoff_acceptance"))
        self.steward._resume_message_obligation(duty, self.store)
        self.assertEqual(handover.effective_parent(meta, self.jobs_path), "successor")
        self.assertEqual(handover.record_retire_handover, writer)
        self.assertEqual(self.jobs_path.read_bytes(), original_jobs)

    def test_completed_legacy_acceptance_is_found_by_the_normal_retire_runner(self):
        import dispatch_seat_handover as handover
        meta = {"attempt_id": "att-terminal-accepted", "dispatch_depth": "1", "worker_type": "owner",
                "parent_sid": "predecessor", "parent_harness": "claude",
                "route_id": "rt-terminal-accepted", "route_hash": "sha256:terminal-accepted",
                "route_node": "owner"}
        original_jobs = ("now\trunning\t0\tjob\tlog\t" +
            ",".join(f"{key}={value}" for key, value in meta.items()) + "\n").encode()
        self.jobs_path.write_bytes(original_jobs)
        with mock.patch.object(handover, "record_retire_handover", return_value={"legacy": True}):
            self.runner.accept_handoff(self.ref, self.caller)
        accepted = peer_message._read_pending(self.ref)["acceptance"]
        self.assertTrue(accepted["settled"])
        self.assertEqual(handover.effective_parent(meta, self.jobs_path), "predecessor")
        acceptance_duty = next(item for item in self.store.list()
                               if item["intent"].get("handoff_acceptance"))
        self.assertTrue(any(item["id"] == accepted["retire_id"]
                            and item["state"] in {"pending", "unknown"}
                            for item in self.store.list()))
        acceptance_duty = self.store.update(
            acceptance_duty["id"], state="complete", result="accepted",
            delivery="scheduled", cleanup="complete")

        terminal_duties = self.steward._settled_handoff_acceptance_duties(self.store)
        replay = next((item for item in terminal_duties
                       if item["id"] == acceptance_duty["id"]), None)
        self.assertIsNotNone(replay)
        with mock.patch.object(handover, "record_retire_handover",
                               side_effect=OSError("legacy ledger retry")):
            self.steward._resume_message_obligation(replay, self.store)
        self.assertEqual(self.store.get(acceptance_duty["id"])["state"], "complete")
        self.steward._resume_message_obligation(
            self.store.get(acceptance_duty["id"]), self.store)
        self.assertEqual(handover.effective_parent(meta, self.jobs_path), "successor")
        self.assertEqual(self.store.get(acceptance_duty["id"])["state"], "complete")
        self.assertEqual(self.jobs_path.read_bytes(), original_jobs)

    def test_sidless_first_input_binds_the_same_handoff_ref_before_acceptance(self):
        import session_tidy
        recipient = {"harness": "codex", "session_id": None,
                     "pane_id": "w1:p2", "name": "new"}
        proof = {"schema": "peer-first-input-process-v1", "harness": "codex",
                 "pane_id": "w1:p2", "pid": 22, "start": "202",
                 "pid_namespace": "pid:[4026531836]"}
        successor = dict(self.successor, session_id=None)
        requester = {"harness": "codex", "session_id": None, "pane": "w1:p2", "server": "default"}
        context = {"card_id": "sidless-card", "target": "w1:p1", "predecessor": self.predecessor,
                   "successor": successor, "requester": requester}
        text, ref = peer_message.prepare_peer_message(
            "[handoff] first turn card", self.sender, recipient, defer=True,
            first_input_process=proof, handoff=context)
        self.assertIn(peer_message.handoff_accept_command(ref), text)
        before_transfer = peer_message._transfer_path(ref).read_bytes()
        with self.assertRaisesRegex(ValueError, "handoff-context-invalid"):
            self.runner.accept_handoff(ref, self.caller)
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=True):
            bound = peer_message.bind_pending_recipient(
                ref, {"harness": "codex", "session_id": "first-session", "pane_id": "w1:p2"},
                process_proof=proof)
            self.assertIsNotNone(bound)
            self.assertIsNone(peer_message.bind_pending_recipient(
                ref, {"harness": "codex", "session_id": "replacement", "pane_id": "w1:p2"},
                process_proof=proof))
            self.assertEqual(peer_message._transfer_path(ref).read_bytes(), before_transfer)
            self.assertEqual(bound["to"]["session_id"], None)
            self.assertEqual(bound["bound_to"], {
                "harness": "codex", "session_id": "first-session", "pane_id": "w1:p2"})
            self.assertEqual(bound["handoff"]["successor"]["session_id"], "first-session")
            self.assertEqual(bound["handoff"]["requester"]["session_id"], "first-session")
            self.assertNotIn("acceptance", bound)
            caller = (session_tidy.Seat("pane", "sidless-seat", "w1:p2"),
                      "codex", "first-session")
            self.steward._retire_target.return_value = (
                "idle", {"harness": "codex", "session_id": "first-session",
                         "name": "new", "pane": "w1:p2"}, None, None)
            accepted, code = self.runner.accept_handoff(ref, caller)
        self.assertEqual(code, 0, accepted)
        self.assertTrue(peer_message._read_pending(ref)["acceptance"]["settled"])
        self.assertEqual(peer_message.pending_delivery_recipient(
            peer_message._read_pending(ref))["session_id"], "first-session")

    def test_owner_peer_report_and_completion_carrier_share_the_exact_native_gate(self):
        producer = {
            "schema": peer_message._RUNTIME_PRODUCER_SCHEMA,
            "duty_id": "registered-batch-" + "a" * 32,
            "jobs": str(self.jobs_path), "attempt_id": "att-native-gate",
            "carrier": "codex-async-rewake", "delivery_id": "delivery-native-gate",
            "receipt_digest": "b" * 64,
            "recipient": {"harness": "codex", "session_id": "successor"},
            "route_id": "rt-native-gate", "route_node": "execute",
        }
        args = self.steward.build_parser().parse_args(["prompt", "w1:p2", "owner report body"])
        outputs = []
        # This case exercises native identity rejection after the executable
        # prerequisite; it must not depend on Herdr being installed on CI.
        with patch_split(self.steward, "_herdr_missing", return_value=False), \
             mock.patch.object(self.steward, "_prompt_current_candidate",
                               return_value=(None, "target-identity-unverified")), \
             mock.patch.object(self.steward, "_herdr_prompt") as send, \
             mock.patch("builtins.print", side_effect=lambda *a, **_k: outputs.append(" ".join(map(str, a)))):
            ordinary_rc = self.steward.cmd_prompt(args)
            completion_rc = self.steward.cmd_prompt(args, producer_binding=producer)
        self.assertEqual((ordinary_rc, completion_rc), (5, 5))
        self.assertEqual(len(outputs), 2)
        self.assertTrue(all(line.startswith("prompted=unverified") for line in outputs))
        send.assert_not_called()

    def test_owner_peer_and_completion_without_herdr_remain_unavailable(self):
        args = self.steward.build_parser().parse_args(["prompt", "w1:p2", "owner report body"])
        outputs = []
        with patch_split(self.steward, "_herdr_missing", return_value=True), \
             mock.patch.object(self.steward, "_prompt_current_candidate") as identity, \
             mock.patch.object(self.steward, "_herdr_prompt") as send, \
             mock.patch("builtins.print", side_effect=lambda *a, **_k: outputs.append(" ".join(map(str, a)))):
            self.assertEqual(self.steward.cmd_prompt(args), 5)
            self.assertEqual(self.steward.cmd_prompt(args, producer_binding={}), 5)
        self.assertEqual(len(outputs), 2)
        self.assertTrue(all(line.startswith("prompted=unverified") for line in outputs))
        self.assertTrue(list(peer_message._pending_rows()))
        identity.assert_not_called()
        send.assert_not_called()

    def test_crash_after_reply_and_after_reservation_reuses_both(self):
        reserve = self.steward.reserve_handoff_retire
        for after in (False, True):
            def crash(*args, **kwargs):
                if after:
                    reserve(*args, **kwargs)
                raise RuntimeError("crash")
            with mock.patch.object(self.steward, "reserve_handoff_retire", side_effect=crash):
                with self.assertRaises(RuntimeError):
                    self.runner.accept_handoff(self.ref, self.caller)
            reply_ref = peer_message._read_pending(self.ref)["acceptance"]["reply_ref"]
            duty = next(d for d in self.store.list(states={"pending", "unknown", "complete"}) if d["intent"].get("handoff_acceptance"))
            self.steward._resume_message_obligation(duty, self.store)
            self.assertEqual(self.store.get(duty["id"])["state"], "complete")
            self.assertEqual(peer_message._read_pending(self.ref)["acceptance"]["reply_ref"], reply_ref)
            self.assertEqual(len([d for d in self.store.list() if d["intent"]["kind"] == "retire"]), 1)

    def test_reincarnated_successor_and_foreign_receiver_cannot_accept(self):
        with mock.patch.object(self.steward, "_retire_foreground", return_value={"pid": 22, "start": "changed"}):
            with self.assertRaises(ValueError):
                self.runner.accept_handoff(self.ref, self.caller)
        with self.assertRaises(ValueError):
            self.runner.accept_handoff(self.ref, (self.caller[0], "codex", "supervisor"))
        self.assertNotIn("acceptance", peer_message._read_pending(self.ref))
        self.assertEqual(self.store.list(), [])

    def test_normal_handoff_binds_card_and_lifetimes_before_delivery_without_acceptance(self):
        import session_tidy as tidy
        from types import SimpleNamespace
        def target(name):
            identity = self.predecessor if name == "w1:p1" else self.successor
            return "idle", {k:v for k,v in identity.items() if k not in {"foreground", "server"}}, None, None
        refs = []
        outcome, exit_code = getattr(self, "handoff_outcome", ("queued", 3))
        def send(args, *, expected_recipient, on_prepared, handoff=None, resolved_recipient=None):
            self.assertEqual(expected_recipient, ("codex", "successor"))
            body = Path(args.body_file).read_text()
            text, ref = peer_message.prepare_peer_message(body, self.sender, self.recipient, defer=True, handoff=handoff)
            on_prepared(ref)
            refs.append(ref)
            row = peer_message._read_pending(ref)
            self.assertEqual(row["handoff"]["card_generation"], 7)
            self.assertEqual(row["handoff"]["card_body_sha256"], hashlib.sha256(body.rstrip("\n").encode()).hexdigest())
            self.assertEqual(row["handoff"]["predecessor"], self.predecessor)
            self.assertEqual(row["handoff"]["successor"], self.successor)
            self.assertNotIn("acceptance", row)
            print(f"prompted={outcome} reason=native-queue")
            return exit_code
        with mock.patch.object(tidy, "read_latest_card", return_value={"generation": 7, "body": "read this card"}), \
             patch_split(tidy, "state_root", return_value=self.tmp_root), \
             mock.patch.object(tidy, "mark_card_handed_off") as marked, \
             mock.patch.object(self.runner, "injected_executable", return_value=None), \
             mock.patch.object(self.steward, "_retire_target", side_effect=target), \
             mock.patch.object(self.steward, "_retire_foreground", side_effect=lambda pane, *a, **kw: (self.predecessor if pane == "w1:p1" else self.successor)["foreground"]), \
             mock.patch.object(self.steward, "_current_session_identity", return_value=("predecessor", "claude")), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=send):
            line, code = self.runner.handoff(tidy.Seat("pane", "old-seat", "w1:p1"), "w1:p2")
        self.assertEqual(code, exit_code)
        self.assertIn(f"prompted={outcome}", line)
        marked.assert_called_once()
        self.assertEqual(self.store.list(), [])

    def test_new_codex_placeholder_and_sidless_handoff_keep_one_native_identity_path(self):
        import session_tidy as tidy
        cases = (("successor", True), (None, False))
        for sid, process_proven in cases:
            with self.subTest(sid=sid):
                expected_observed = []
                prepared = []
                def target(pane):
                    if pane == "w1:p1":
                        return "idle", {key: value for key, value in self.predecessor.items()
                                         if key not in {"foreground", "server"}}, None, None
                    raw = dict(self.successor, session_id="-")
                    return "idle", {key: value for key, value in raw.items()
                                     if key not in {"foreground", "server"}}, None, None
                def candidate(pane, *, expected_harness=None, expected_sid=None,
                              target_observation=None, **_kwargs):
                    observed = target_observation or self.steward._retire_target(pane)
                    state, ident = observed[:2]
                    reason = observed[3] if len(observed) > 3 else None
                    if reason:
                        return None, reason
                    native_sid = sid
                    identity = dict(ident, session_id=native_sid, server="default")
                    return {"state": state, "harness": "codex", "session_id": native_sid,
                            "pane": pane, "name": "new", "_identity": identity,
                            "_pane_info": {"pane_id": pane,
                                "foreground_processes": [{"pid": 22}]},
                            "_native_session_id": native_sid}, None
                def send(args, *, expected_recipient, on_prepared, handoff=None, resolved_recipient=None):
                    expected_observed.append(expected_recipient)
                    if sid is None:
                        recipient = {"harness": "codex", "session_id": None,
                                     "pane_id": "w1:p2", "name": "new"}
                        proof = {"schema": "peer-first-input-process-v1", "harness": "codex",
                                 "pane_id": "w1:p2", "pid": 22, "start": "202",
                                 "pid_namespace": "pid:[4026531836]"}
                    else:
                        recipient = dict(self.recipient)
                        proof = None
                    body = Path(args.body_file).read_text()
                    _text, ref = peer_message.prepare_peer_message(
                        body, self.sender, recipient, defer=True, first_input_process=proof)
                    on_prepared(ref)
                    prepared.append(peer_message._read_pending(ref))
                    print("prompted=true reason=exact-peer-ref")
                    return 0
                with mock.patch.object(tidy, "read_latest_card",
                                       return_value={"id": "card-startup", "body": "exact card"}), \
                     patch_split(tidy, "state_root", return_value=self.tmp_root), \
                     mock.patch.object(tidy, "mark_card_handed_off"), \
                     mock.patch.object(self.runner, "injected_executable", return_value=None), \
                     mock.patch.object(self.steward, "_retire_target", side_effect=target), \
                     mock.patch.object(self.steward, "_prompt_current_candidate", side_effect=candidate), \
                     mock.patch.object(self.steward, "_retire_foreground",
                                       return_value=self.successor["foreground"]), \
                     mock.patch.object(self.steward, "_current_session_identity",
                                       return_value=("predecessor", "claude")), \
                     mock.patch.object(self.steward, "cmd_prompt", side_effect=send):
                    line, code = self.runner.handoff(tidy.Seat("pane", "old-seat", "w1:p1"), "w1:p2")
                self.assertEqual((code, expected_observed), (0, [("codex", sid)]))
                self.assertIn("prompted=true", line)
                row = prepared[0]
                self.assertEqual(row["handoff"]["successor"]["session_id"], sid)
                if process_proven:
                    self.assertEqual(row["to"]["session_id"], "successor")
                    self.assertNotIn("first_input_process", row)
                else:
                    self.assertIsNone(row["to"]["session_id"])
                    self.assertEqual(row["to"]["pane_id"], "w1:p2")
                    self.assertEqual(row["first_input_process"]["pid"], 22)
                    self.assertIsNone(row["handoff"]["requester"]["session_id"])

    def test_unverified_send_keeps_exact_retained_handoff(self):
        self.handoff_outcome = ("unverified", 5)
        self.test_normal_handoff_binds_card_and_lifetimes_before_delivery_without_acceptance()

    def test_acceptance_reservation_uses_existing_cancelled_retry_lineage(self):
        request = peer_message._read_pending(self.ref)["handoff"]["requester"]
        original_id = self.steward.peer_obligations.stable_duty_id("retire", self.predecessor, "w1:p1")
        self.store.create(original_id, "retire", self.predecessor, {"target": "w1:p1", "requester": request})
        self.store.update(original_id, state="cancelled", cleanup="complete")
        retry = self.steward.reserve_handoff_retire("w1:p1", self.predecessor, request)
        self.assertNotEqual(retry, original_id)
        self.assertEqual(self.store.get(retry)["intent"]["retry_of"], original_id)
        self.assertEqual(self.store.get(retry)["intent"]["requester"], request)
        self.assertEqual(self.steward.reserve_handoff_retire("w1:p1", self.predecessor, request), retry)
        self.assertEqual(self.store.get(original_id)["state"], "cancelled")

    def test_original_retire_request_is_preserved_with_unknown_current_foreground(self):
        request = peer_message._read_pending(self.ref)["handoff"]["requester"]
        original = self.store.create("retire-c375ee7af4e37ec3085239d1b7bd98db", "retire", self.predecessor,
                                     {"target": "w1:p1", "requester": request})
        unknown = dict(self.predecessor, foreground=None)
        reserved = self.steward.reserve_handoff_retire("w1:p1", unknown, request)
        self.assertEqual(reserved, original["id"])
        self.assertEqual(self.store.get(reserved)["intent"], original["intent"])
        with self.assertRaises(ValueError):
            self.steward.reserve_handoff_retire("w1:p1", unknown, dict(request, session_id="supervisor"))

    def test_concurrent_duplicate_keeps_one_reply_and_reservation(self):
        barrier = threading.Barrier(2)
        results = []
        def accept():
            barrier.wait()
            try:
                results.append(self.runner.accept_handoff(self.ref, self.caller)[1])
            except BlockingIOError:
                results.append("busy")
        workers = [threading.Thread(target=accept) for _ in range(2)]
        for w in workers: w.start()
        for w in workers: w.join()
        self.runner.accept_handoff(self.ref, self.caller)
        self.assertIn(0, results)
        self.assertEqual(len([d for d in self.store.list() if d["intent"]["kind"] == "retire"]), 1)

    def _assert_acceptance_recovers(self):
        duty = next(d for d in self.store.list() if d["intent"].get("handoff_acceptance"))
        self.steward._resume_message_obligation(duty, self.store)
        accepted = peer_message._read_pending(self.ref)["acceptance"]
        self.assertTrue(accepted["settled"])
        self.assertEqual(self.store.get(duty["id"])["state"], "complete")
        self.assertEqual(len([d for d in self.store.list() if d["intent"]["kind"] == "retire"]), 1)
        reply = peer_message._read_pending(accepted["reply_ref"])
        peer_message.receive_peer_message(reply["text"], self.sender)
        self.runner.accept_handoff(self.ref, self.caller)
        self.assertEqual(peer_message._read_pending(accepted["reply_ref"])["state"], "received")
        self.assertEqual(peer_message._read_pending(self.ref)["acceptance"], accepted)

    def test_reply_preparation_interruption_does_not_publish_poisoned_slot(self):
        reply_ref = hashlib.sha256(("handoff-accept:" + self.ref).encode()).hexdigest()[:32]
        dump = peer_message.json.dump
        def interrupted(record, *args, **kwargs):
            if record.get("message_id") == reply_ref:
                raise RuntimeError("interrupted-write")
            return dump(record, *args, **kwargs)
        with mock.patch.object(peer_message.json, "dump", side_effect=interrupted):
            with self.assertRaises(RuntimeError):
                self.runner.accept_handoff(self.ref, self.caller)
        self.assertFalse(peer_message._transfer_path(reply_ref).exists())
        self.assertFalse(list(peer_message._transfer_path(reply_ref).parent.glob(".handoff-reply-*")))
        self._assert_acceptance_recovers()

    def test_complete_reply_publication_before_pending_row_recovers(self):
        reply_ref = hashlib.sha256(("handoff-accept:" + self.ref).encode()).hexdigest()[:32]
        save = peer_message._save_pending
        def interrupted(row):
            if row["ref"] == reply_ref:
                raise RuntimeError("before-pending-row")
            return save(row)
        with mock.patch.object(peer_message, "_save_pending", side_effect=interrupted):
            with self.assertRaises(RuntimeError):
                self.runner.accept_handoff(self.ref, self.caller)
        published = peer_message._transfer_path(reply_ref).read_bytes()
        self.assertEqual(json.loads(published)["message_id"], reply_ref)
        self.assertIsNone(peer_message._read_pending(reply_ref))
        self._assert_acceptance_recovers()
        self.assertEqual(peer_message._transfer_path(reply_ref).read_bytes(), published)

    def test_reply_courier_registration_interruption_recovers(self):
        schedule = self.steward._schedule_message_obligation
        def interrupted(row, *args, **kwargs):
            if row["ref"] != self.ref:
                raise RuntimeError("before-reply-courier")
            return schedule(row, *args, **kwargs)
        with mock.patch.object(self.steward, "_schedule_message_obligation", side_effect=interrupted):
            with self.assertRaises(RuntimeError):
                self.runner.accept_handoff(self.ref, self.caller)
        self._assert_acceptance_recovers()

    def test_conflicting_existing_reply_is_never_replaced(self):
        ref = peer_message.schedule_acceptance_reply(self.ref, self.recipient, self.sender)
        path = peer_message._transfer_path(ref)
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "reply-conflict"):
            peer_message.schedule_acceptance_reply(self.ref, dict(self.recipient, session_id="foreign"), self.sender)
        self.assertEqual(path.read_bytes(), before)

    def test_native_acceptance_without_either_pane_retains_reply_and_retire_continuation(self):
        import session_tidy as tidy
        original = json.loads(json.dumps(peer_message._read_pending(self.ref)))
        for missing in ("predecessor", "successor"):
            with self.subTest(missing=missing):
                _text, ref = peer_message.prepare_peer_message("card without " + missing, self.sender, self.recipient, defer=True)
                row = peer_message._read_pending(ref)
                row["handoff"] = json.loads(json.dumps(original["handoff"]))
                context = row["handoff"]
                context[missing]["pane"] = ""
                context[missing]["foreground"] = None
                context["target"] = context["predecessor"].get("pane")
                context["requester"]["pane"] = context["successor"].get("pane")
                peer_message._save_pending(row)
                caller = self.caller if missing == "predecessor" else (
                    tidy.Seat("native", "native-successor", harness="codex", sid="successor"), "codex", "successor")
                with mock.patch.object(self.steward, "reserve_handoff_retire") as reserve, \
                     mock.patch.object(self.steward, "_retire_subject_state", return_value="same") as subject:
                    # The old session is still running. Exercise the public CLI entry; it delegates to
                    # the actual accept/settle functions.
                    args = tidy.build_parser().parse_args(["handoff", "accept", ref])
                    output = io.StringIO()
                    with mock.patch.object(tidy, "resolve_caller", return_value=caller), contextlib.redirect_stdout(output):
                        code = tidy.cmd_handoff(args)
                    self.assertEqual(code, 0, output.getvalue())
                    self.assertIn("retire=deferred", output.getvalue())
                    self.assertNotIn("request_id=", output.getvalue())
                    saved = peer_message._read_pending(ref)["acceptance"]
                    self.assertTrue(saved["read_and_accepted"])
                    self.assertFalse(saved["settled"])
                    self.assertNotIn("retire_id", saved)
                    duty = next(d for d in self.store.list() if d["intent"].get("handoff_acceptance") and d["intent"]["ref"] == ref)
                    self.steward._resume_message_obligation(duty, self.store)
                    self.assertEqual(self.store.get(duty["id"])["state"], "pending")
                    self.assertEqual(peer_message._read_pending(ref)["acceptance"]["reply_ref"], saved["reply_ref"])
                    reserve.assert_not_called()
                    if missing == "successor":
                        # Its known process ended: the handoff does not wait for a window it cannot have.
                        subject.return_value = "gone"
                        self.steward._resume_message_obligation(self.store.get(duty["id"]), self.store)
                        self.assertEqual(self.store.get(duty["id"])["state"], "complete")

    def test_unverified_successor_lifetimes_cannot_accept(self):
        original = peer_message._read_pending(self.ref)
        known = self.successor["foreground"]
        cases = [(known, None), ({"pid": 22}, known),
                 ({"pid": True, "start": "202"}, known),
                 ({"pid": 22, "start": "invalid"}, known),
                 (known, {"pid": 22, "start": 0})]
        for recorded, current in cases:
            with self.subTest(recorded=recorded, current=current):
                row = json.loads(json.dumps(original))
                row["handoff"]["successor"]["foreground"] = recorded
                peer_message._save_pending(row)
                with mock.patch.object(self.steward, "_retire_foreground", return_value=current):
                    with self.assertRaisesRegex(ValueError, "lifetime-unverified"):
                        self.runner.accept_handoff(self.ref, self.caller)
                self.assertNotIn("acceptance", peer_message._read_pending(self.ref))
                self.assertEqual(self.store.list(), [])
        peer_message._save_pending(original)
        with patch_split(self.steward, "_pid_identity_ok", return_value=False):
            with self.assertRaisesRegex(ValueError, "lifetime-unverified"):
                self.runner.accept_handoff(self.ref, self.caller)
        self.assertEqual(self.store.list(), [])
        self.runner.accept_handoff(self.ref, self.caller)
        self.assertTrue(peer_message._read_pending(self.ref)["acceptance"]["settled"])

    def test_unknown_fresh_predecessor_never_books_a_new_lifetime(self):
        requester = peer_message._read_pending(self.ref)["handoff"]["requester"]
        with self.assertRaisesRegex(ValueError, "predecessor-lifetime-unverified"):
            self.steward.reserve_handoff_retire("w1:p1", dict(self.predecessor, foreground=None), requester)
        self.assertEqual(self.store.list(), [])

    def test_presend_refusals_do_not_consume_card(self):
        import session_tidy as tidy
        import subprocess
        def target(name):
            ident = self.predecessor if name == "w1:p1" else self.successor
            return "idle", {k:v for k,v in ident.items() if k not in {"foreground", "server"}}, None, None
        for injected in (None, Path("/isolated/fake-steward")):
            for verdict in ("prompted=false reason=target-identity-changed",
                            "prompted=unverified reason=peer-pending-or-transfer-unavailable"):
                with self.subTest(injected=injected, verdict=verdict):
                    def refused(*args, **kwargs):
                        print(verdict)
                        return 5
                    with mock.patch.object(tidy, "read_latest_card", return_value={"id":"card", "body":"continue me"}), \
                         patch_split(tidy, "state_root", return_value=self.tmp_root), \
                         mock.patch.object(tidy, "mark_card_handed_off") as marked, \
                         mock.patch.object(self.runner, "injected_executable", return_value=injected), \
                         mock.patch.object(self.steward, "_retire_target", side_effect=target), \
                         mock.patch.object(self.steward, "_current_session_identity", return_value=("predecessor", "claude")), \
                         mock.patch.object(self.steward, "cmd_prompt", side_effect=refused), \
                         mock.patch.object(self.runner.subprocess, "run", return_value=subprocess.CompletedProcess([],5,verdict,"")):
                        line, code = self.runner.handoff(tidy.Seat("pane","old","w1:p1"), "w1:p2")
                    self.assertEqual(code, 5)
                    marked.assert_not_called()
                    self.assertIn(verdict, line)


class SupervisedHandoffTest(_TmpRootMixin, unittest.TestCase):
    """A supervisor names the source; the sealed sender stays that observed source."""

    def setUp(self):
        super().setUp()
        running_windows(self, {11: "101", 22: "202", 33: "303"})
        import session_tidy as tidy
        import session_tidy_runner as runner
        import dispatch_seat_handover as handover
        self.tidy, self.runner, self.handover = tidy, runner, handover
        delivered = mock.patch.object(runner, "_handoff_delivered", return_value=True)
        delivered.start(); self.addCleanup(delivered.stop)
        self.steward = runner._handoff_steward()
        self.addCleanup(set_split, self.steward, "peer_message", self.steward.peer_message)
        set_split(self.steward, "peer_message", peer_message)
        self.p_seat = tidy.session_seat(tidy._pane_seat_of("w1:p1"), "claude", "predecessor")
        tidy.record_event(self.p_seat, "claude", "predecessor", "start", source="startup",
                          cwd=str(self.tmp_root), transcript=str(self.tmp_root / "source.jsonl"))
        self.identities = {
            "w1:p1": {"harness": "claude", "session_id": "predecessor", "name": "old",
                      "pane": "w1:p1", "server": "default",
                      "foreground": {"pid": 11, "start": "101"}},
            "w1:p2": {"harness": "codex", "session_id": "successor", "name": "new",
                      "pane": "w1:p2", "server": "default",
                      "foreground": {"pid": 22, "start": "202"}},
        }
        self.states = {"w1:p1": "idle", "w1:p2": "idle"}
        self.successor_sid = "successor"
        self.successor_pane = "w1:p2"
        self.start_failure = False
        self.start_calls = []
        self.start_retained = []
        self.bodies = []
        self.store = self.steward.peer_obligations.ObligationStore(self.tmp_root / "obligations")

        def current_candidate(pane, *, expected_harness=None, expected_sid=None,
                              expected_name=None, require_process_session=False,
                              target_observation=None, pane_info=None, native_address=None,
                              **_kwargs):
            ident = self.identities.get(pane)
            if ident is None:
                return None, "target-not-found"
            ident = dict(ident)
            if pane == self.successor_pane and self.successor_sid is None:
                ident["session_id"] = None
            session_id = peer_message.usable_session_id(ident.get("session_id"))
            if expected_harness and ident.get("harness") != expected_harness:
                return None, "target-identity-changed"
            if expected_sid and session_id != expected_sid:
                return None, "target-identity-changed"
            if require_process_session and not session_id:
                return None, "target-identity-unverified"
            info = {"pane_id": pane,
                    "foreground_processes": [{"pid": ident["foreground"]["pid"]}]}
            return {"state": self.states.get(pane, "idle"), "harness": ident["harness"],
                    "session_id": session_id, "pane": pane, "name": ident.get("name"),
                    "_identity": dict(ident, session_id=session_id), "_pane_info": info,
                    "_native_session_id": (session_id if require_process_session
                                           else (session_id or None))}, None

        def retire_target(pane):
            ident = self.identities.get(pane)
            if ident is None:
                return ("agent-not-found",
                        {"harness": "-", "session_id": "-", "name": pane, "pane": "-"}, 2, None)
            return (self.states.get(pane, "idle"),
                    {key: value for key, value in ident.items() if key != "foreground"}, 0, None)

        def start_request(args):
            self.start_calls.append({"kind": args.kind, "beside": args.beside,
                                     "cwd": args.cwd, "name": args.name})
            if self.start_failure:
                print("started=false reason=herdr-start-error agent=codex name=x pane=-")
                return 1
            args.pane = self.successor_pane
            self.steward._mark_seat_successor(
                args.pane, args.beside, args.kind, self.successor_sid or "")
            print(f"started=true agent={args.kind} name={args.name} pane={args.pane} "
                  f"permission_mode=bypass session_id={self.successor_sid or '-'} managed=-")
            return 0

        patches = [
            mock.patch.object(runner, "_handoff_steward", return_value=self.steward),
            mock.patch.object(self.steward, "_retire_target", side_effect=retire_target),
            mock.patch.object(self.steward, "_prompt_current_candidate",
                              side_effect=current_candidate),
            mock.patch.object(self.steward, "_retire_foreground",
                              side_effect=lambda pane, *a, **kw:
                              dict(self.identities[pane]["foreground"])),
            mock.patch.object(self.steward, "_retire_pane_info", return_value=None),
            patch_split(self.steward, "_pid_identity_ok", return_value=True),
            mock.patch.object(self.steward, "_native_opencode_turn", return_value=None),
            patch_split(self.steward, "_herdr_missing", return_value=False),
            mock.patch.object(self.steward, "_current_session_identity",
                              return_value=("supervisor", "claude")),
            mock.patch.object(self.steward, "_start_request", side_effect=start_request),
            mock.patch.object(self.steward, "_retain_start_failure",
                              side_effect=lambda *a, **kw: self.start_retained.append(True)),
            mock.patch.object(self.steward.peer_obligations, "ObligationStore",
                              return_value=self.store),
            mock.patch.object(self.steward.peer_obligations, "ensure_normal_runner"),
            mock.patch.object(self.steward, "_HERDR_SESSION", None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.tidy.main(argv)
        return code, [line for line in out.getvalue().splitlines() if line.strip()], err.getvalue()

    def _write_source_card(self, body, prompt_seq, *, harness="claude", sid="predecessor",
                           pane="w1:p1"):
        seat = self.tidy.session_seat(self.tidy._pane_seat_of(pane), harness, sid)
        return self.tidy.write_card(seat, harness, sid, body, cwd=str(self.tmp_root),
                                    prompt_seq=prompt_seq, handoff_prompt_seq=prompt_seq)

    def _advance(self, count, *, harness="claude", sid="predecessor", pane="w1:p1"):
        seat = self.tidy.session_seat(self.tidy._pane_seat_of(pane), harness, sid)
        for _ in range(count):
            self.tidy.bump_prompt_seq(seat, harness, sid, self.tidy.now_epoch())

    def _register_job(self, *, parent_sid="predecessor", parent_harness="claude",
                      attempt="att-supervised"):
        meta = {"attempt_id": attempt, "dispatch_depth": "1", "worker_type": "owner",
                "parent_sid": parent_sid, "parent_harness": parent_harness,
                "route_id": "rt-" + attempt, "route_hash": "sha256:" + attempt,
                "route_node": "owner"}
        self.jobs_path.write_text(
            "now\trunning\t0\tjob\tlog\t"
            + ",".join(f"{key}={value}" for key, value in meta.items()) + "\n")
        return meta

    def _pending_handoffs(self):
        rows = []
        for path in peer_message._pending_dir().glob("*.json"):
            try:
                row = peer_message._read_pending(path.stem)
            except (OSError, ValueError):
                continue
            if row and row.get("handoff"):
                rows.append(row)
        return rows

    def _pending_count(self):
        return len(list(peer_message._pending_dir().glob("*.json")))

    def _lineage_rows(self, pane):
        return [row for row in self.tidy._read_ledger_lines(self.tidy._pane_seat_of(pane))
                if row.get("event") == "handover" and row.get("source") == "retire"]

    def _card_generations(self):
        folder = self.tidy.state_root() / "cards"
        if not folder.is_dir():
            return {}
        return {path.name: json.loads(path.read_text(encoding="utf-8"))["generation"]
                for path in folder.glob("*.json")}

    def _fake_prompt(self, args, *, expected_recipient=None, on_prepared=None, handoff=None,
                     resolved_recipient=None, sender=None):
        body = Path(args.body_file).read_text(encoding="utf-8")
        self.bodies.append(body)
        harness, sid = expected_recipient
        recipient = {"harness": harness, "session_id": sid,
                     "name": (resolved_recipient or {}).get("name")}
        proof = None
        if sid is None:
            pane = resolved_recipient["pane"]
            foreground = self.identities[pane]["foreground"]
            recipient["pane_id"] = pane
            proof = {"schema": "peer-first-input-process-v1", "harness": harness,
                     "pane_id": pane, "pid": foreground["pid"],
                     "start": foreground["start"],
                     "pid_namespace": "pid:[4026531836]"}
        from_identity = sender or {"harness": "claude", "session_id": "supervisor"}
        _text, ref = peer_message.prepare_peer_message(
            body, {"harness": from_identity["harness"],
                   "session_id": from_identity["session_id"]},
            recipient, defer=True, handoff=handoff, first_input_process=proof,
            original_target=args.target, server="default")
        if on_prepared:
            on_prepared(ref)
        print("prompted=true")
        return 0

    def test_supervisor_command_records_the_typed_cutover_and_reserves_retire(self):
        meta = self._register_job()
        self._write_source_card("진행 중: 카드 본문", prompt_seq=0)
        def codex_receives(ref, **_kwargs):
            # Stand-in for the exact Codex queue and its native receipt: only the
            # row's received state makes the prompt report true.
            with peer_message.pending_lock(ref):
                peer_message._save_pending(dict(peer_message._read_pending(ref), state="received"))
            return {"ok": True, "status": "received"}
        with mock.patch.object(peer_message, "deliver_pending_codex", side_effect=codex_receives), \
             mock.patch.object(self.steward, "_codex_shell_start_gate", return_value=False), \
             mock.patch.object(self.steward, "_record", wraps=self.steward._record) as recorded:
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        line = lines[-1]
        self.assertTrue(line.startswith("started=true pane=w1:p2 session_id=successor"), line)
        self.assertIn("source=claude:predeces", line)
        self.assertIn("source_state=idle", line)
        self.assertIn("card=current", line)
        self.assertIn("transcript=none", line)
        self.assertIn("lineage=at-accept", line)
        self.assertIn("prompted=true", line)

        rows = self._pending_handoffs()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["from"]["harness"], row["from"]["session_id"],
                          row["from"].get("pane_id")), ("claude", "predecessor", "w1:p1"))
        # The sealed sender is the predecessor, so the peer ledger row names the
        # source session's project, not the supervisor shell's working directory.
        self.assertNotEqual(os.path.basename(os.getcwd()), os.path.basename(str(self.tmp_root)))
        sent = [call.kwargs for call in recorded.call_args_list
                if call.kwargs.get("transfer_ref") == row["ref"]]
        self.assertEqual(len(sent), 1, recorded.call_args_list)
        self.assertEqual(sent[0]["from_identity"],
                         ("predecessor", "claude", os.path.basename(str(self.tmp_root))))
        context = row["handoff"]
        self.assertEqual(context["target"], "w1:p1")
        self.assertEqual(context["predecessor"]["pane"], "w1:p1")
        self.assertEqual(context["relayed_by"],
                         {"harness": "claude", "session_id": "supervisor"})

        self.assertEqual((self._lineage_rows("w1:p2"), self.handover.effective_parent(meta, self.jobs_path)),
                         ([], "predecessor"), "a card that was sent has handed nothing on")
        accepted, code = self.runner.accept_handoff(
            row["ref"], (self.tidy._pane_seat_of("w1:p2"), "codex", "successor"))
        self.assertEqual(code, 0, accepted)
        self.assertIn("retire=reserved", accepted)
        ledger = self._lineage_rows("w1:p2")
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["from"], {"harness": "claude", "sid": "predecessor"})
        self.assertEqual((ledger[0]["harness"], ledger[0]["sid"]), ("codex", "successor"))
        resolution = self.handover.resolve_recipient(
            "seat-successor", session="predecessor", harness="claude")
        self.assertEqual((resolution.session_id, resolution.harness, resolution.state),
                         ("successor", "codex", "confirmed"))
        self.assertEqual(self.handover.effective_parent(meta, self.jobs_path), "successor")

        acceptance = peer_message._read_pending(row["ref"])["acceptance"]
        duty = self.store.get(acceptance["retire_id"])
        self.assertEqual(duty["intent"]["identity"]["pane"], "w1:p1")
        self.assertEqual(duty["intent"]["requester"]["session_id"], "successor")

    def test_existing_target_form_skips_a_new_start(self):
        self._register_job()
        self._write_source_card("진행 중: 카드", prompt_seq=0)
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "w1:p2"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertEqual(self.start_calls, [])
        self.assertTrue(lines[-2].startswith("started=existing pane=w1:p2"), lines[-2])
        self.assertIn("lineage=at-accept", lines[-2])
        self.assertIn("say=The card reached the receiver", lines[-1])
        row = self._pending_handoffs()[0]
        self.assertEqual((row["from"]["harness"], row["from"]["session_id"]),
                         ("claude", "predecessor"))
        self.assertEqual(row["handoff"]["target"], "w1:p1")

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})   # Korean card words
    def test_missing_card_with_a_transcript_seals_the_previous_conversation_line(self):
        self._register_job()
        self._advance(2)
        transcript = {"path": "/short/source.jsonl", "status": "available"}
        with mock.patch.object(self.tidy, "_lineage_transcript", return_value=transcript), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertIn("card=composed", lines[-1])
        self.assertIn("transcript=attached", lines[-1])
        self.assertIn("lineage=at-accept", lines[-1])
        self.assertEqual(self.bodies[0].splitlines()[0],
                         "이전 대화: claude predeces · 원문 /short/source.jsonl")
        row = self._pending_handoffs()[0]
        self.assertEqual(row["handoff"]["prompt_seq"], 2)
        accepted, code = self.runner.accept_handoff(
            row["ref"], (self.tidy._pane_seat_of("w1:p2"), "codex", "successor"))
        self.assertEqual(code, 0, accepted)
        self.assertIn("retire=reserved", accepted)

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})   # Korean card words
    def test_stale_card_with_a_transcript_keeps_the_old_body_and_seals_at_the_frontier(self):
        self._register_job()
        card = self._write_source_card("진행 중: 오래된 카드", prompt_seq=0)
        self._advance(2)
        transcript = {"path": "/short/source.jsonl", "status": "available"}
        with mock.patch.object(self.tidy, "_lineage_transcript", return_value=transcript), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertIn("card=composed transcript=attached", lines[-1])
        body = self.bodies[0]
        self.assertEqual(body.splitlines()[0],
                         "이전 대화: claude predeces · 원문 /short/source.jsonl")
        self.assertIn("진행 중: 오래된 카드", body)
        row = self._pending_handoffs()[0]
        self.assertEqual(row["handoff"]["prompt_seq"], 2)
        self.assertGreater(self.tidy.read_latest_card(self.p_seat)["generation"], card["generation"])
        accepted, code = self.runner.accept_handoff(
            row["ref"], (self.tidy._pane_seat_of("w1:p2"), "codex", "successor"))
        self.assertEqual(code, 0, accepted)
        self.assertIn("retire=reserved", accepted)

    def test_a_message_read_while_the_successor_was_starting_is_after_a_composed_card(self):
        # The card's words are settled before the new window opens, though it is written after.
        old = {"harness": "claude", "session_id": "predecessor"}
        for transcript in ({"path": "/short/source.jsonl", "status": "available"}, {"path": None, "status": "missing"}):
            with self.subTest(transcript=transcript["status"]):
                self.setUp()
                self.states["w1:p1"] = "working"
                self._write_source_card("진행 중: 카드", prompt_seq=0)
                start, texts = self.steward._start_request.side_effect, []

                def starting(args):
                    text, _ = peer_message.prepare_peer_message(
                        "report", {"harness": "codex", "session_id": "other"}, old, defer=True)
                    self.assertEqual(peer_message.receive_peer_message(text, old), 0)
                    texts.append(text)
                    return start(args)
                with mock.patch.object(self.tidy, "_lineage_transcript", return_value=transcript), \
                     mock.patch.object(self.steward, "_start_request", side_effect=starting), \
                     mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
                    code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
                self.assertEqual(code, 0, (lines, stderr))
                self.assertIn("card=composed", lines[-1])
                row, = self._pending_handoffs()
                self.runner.accept_handoff(row["ref"], (self.tidy._pane_seat_of("w1:p2"), "codex", "successor"))
                accepted = peer_message._read_pending(row["ref"])["acceptance"]
                folder = self.tidy.handoff_capture_path(self.p_seat, row["handoff"]["capture"])
                manifest = json.loads((folder / f"manifest-{accepted['captured_update']['digest']}.json").read_text())
                self.assertEqual([Path(item["path"]).read_text() for item in manifest["inputs"]], texts)
                self.doCleanups()

    def test_stale_card_without_a_transcript_defers_retire_at_acceptance(self):
        self._register_job()
        self._write_source_card("진행 중: 오래된 카드", prompt_seq=0)
        self._advance(2)
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertIn("card=kept-stale", lines[-1])
        self.assertIn("transcript=none", lines[-1])
        self.assertEqual(self.bodies[0], "진행 중: 오래된 카드\n")
        row = self._pending_handoffs()[0]
        self.assertEqual(row["handoff"]["prompt_seq"], 0)
        accepted, code = self.runner.accept_handoff(
            row["ref"], (self.tidy._pane_seat_of("w1:p2"), "codex", "successor"))
        self.assertEqual(code, 0, accepted)
        self.assertIn("retire=deferred", accepted)
        self.assertIn("handoff-context-new-input", accepted)
        self.assertFalse(peer_message._read_pending(row["ref"])["acceptance"]["settled"])

    def test_no_card_and_no_transcript_starts_nothing(self):
        self._register_job()
        before_cards = self._card_generations()
        before_lineage = len(self._lineage_rows("w1:p2"))
        before_pending = self._pending_count()
        before_duties = self.store.list()
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 1, (lines, stderr))
        self.assertIn("prompted=false reason=no-card", lines[-1])
        self.assertEqual(self.start_calls, [])
        self.assertEqual(self.bodies, [])
        self.assertEqual(self._card_generations(), before_cards)
        self.assertEqual(len(self._lineage_rows("w1:p2")), before_lineage)
        self.assertEqual(self._pending_count(), before_pending)
        self.assertEqual(self.store.list(), before_duties)

    def test_start_failure_keeps_every_generation_lineage_pending_and_obligation(self):
        self._register_job()
        card = self._write_source_card("진행 중: 카드", prompt_seq=0)
        self.start_failure = True
        before_lineage = len(self._lineage_rows("w1:p2"))
        before_pending = self._pending_count()
        before_duties = self.store.list()
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 1, (lines, stderr))
        self.assertIn("started=false", lines[-1])
        self.assertIn("herdr-start-error", lines[-1])
        self.assertEqual(self.start_retained, [])
        self.assertEqual(self.bodies, [])
        self.assertEqual(self.tidy.read_latest_card(self.p_seat)["generation"], card["generation"])
        self.assertEqual(len(self._lineage_rows("w1:p2")), before_lineage)
        self.assertEqual(self._pending_count(), before_pending)
        self.assertEqual(self.store.list(), before_duties)

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})   # Korean card words
    def test_working_source_is_handed_over_immediately_with_the_working_line(self):
        self._register_job()
        self.states["w1:p1"] = "working"
        self._write_source_card("진행 중: 카드", prompt_seq=0)
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertIn("source_state=working", lines[-1])
        self.assertIn("card=composed", lines[-1])
        self.assertEqual(
            self.bodies[0].splitlines()[0],
            "앞 세션 작업 중: claude predeces는 아직 하던 일을 진행 중입니다. "
            "인계가 수락되면 앞 세션이 유휴 상태가 된 뒤 종료를 시도합니다.")
        row = self._pending_handoffs()[0]
        accepted, code = self.runner.accept_handoff(
            row["ref"], (self.tidy._pane_seat_of("w1:p2"), "codex", "successor"))
        self.assertEqual(code, 0, accepted)
        self.assertIn("retire=reserved", accepted)

    def test_sidless_successor_reports_at_accept_and_records_one_row_on_acceptance(self):
        self._register_job()
        self._write_source_card("진행 중: 카드", prompt_seq=0)
        self.successor_sid = None
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertIn("session_id=-", lines[-1])
        self.assertIn("lineage=at-accept", lines[-1])
        self.assertEqual(self._lineage_rows("w1:p2"), [])
        row = self._pending_handoffs()[0]
        proof = row["first_input_process"]
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=True):
            bound = peer_message.bind_pending_recipient(
                row["ref"], {"harness": "codex", "session_id": "first-session",
                             "pane_id": "w1:p2"}, process_proof=proof)
        self.assertIsNotNone(bound)
        self.identities["w1:p2"]["session_id"] = "first-session"
        self.successor_sid = "first-session"
        accepted, code = self.runner.accept_handoff(
            row["ref"], (self.tidy._pane_seat_of("w1:p2"), "codex", "first-session"))
        self.assertEqual(code, 0, accepted)
        self.assertEqual(len(self._lineage_rows("w1:p2")), 1)

    def test_started_codex_handoff_keeps_the_first_native_lifetime_until_receipt(self):
        import session_shell
        from dispatch_contract import process_start_ticks

        self._write_source_card("진행 중: 첫 인계", prompt_seq=0)
        self.successor_sid = None
        self.identities[self.successor_pane]["foreground"] = {
            "pid": os.getpid(), "start": process_start_ticks(os.getpid())}

        def submit(ref, harness, sid):
            row = peer_message._read_pending(ref)
            self.assertEqual((harness, sid), ("codex", None))
            proof = row["first_input_process"]
            claim = peer_message.claim_pending_first_input(ref, row["to"], proof)
            self.assertIsNotNone(claim)
            peer_message.mark_pending_prompt_queued(ref, claim["rpc_claim"],
                                                  receipt="native-first-input-submitted")
            return {"ok": True}

        with mock.patch.object(session_shell, "deliver_pending", side_effect=submit), \
             mock.patch.object(self.tidy, "_lineage_transcript", return_value={"status": "missing"}):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertIn("lineage=at-accept", lines[-1])
        self.assertIn("prompted=queued", lines[-1])
        self.assertEqual(self._lineage_rows("w1:p2"), [])
        row, = self._pending_handoffs()
        self.assertIsNone(row["handoff"]["successor"]["session_id"])
        self.assertEqual(row["to"]["pane_id"], self.successor_pane)
        recipient = {"harness": "codex", "session_id": "first-session"}
        caller = (self.tidy._pane_seat_of(self.successor_pane), "codex", "first-session")
        self.successor_sid = self.identities[self.successor_pane]["session_id"] = "first-session"
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=False):
            peer_message.receive_peer_message(row["text"], recipient)
        self.assertIsNone(peer_message.pending_delivery_recipient(peer_message._read_pending(row["ref"])))
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=True):
            peer_message.receive_peer_message(row["text"], recipient)
        received = peer_message._read_pending(row["ref"])
        self.assertEqual(received["state"], "received")
        self.assertEqual(received["handoff"]["requester"]["session_id"], "first-session")
        with mock.patch.object(self.tidy, "resolve_caller", return_value=caller), \
             mock.patch.object(self.runner, "_handoff_steward", return_value=self.steward):
            guidance = peer_message.receiver_guidance(row["text"], recipient, cwd=str(self.tmp_root))
        self.assertIn("handoff accept " + row["ref"], guidance)

        accepted, code = self.runner.accept_handoff(row["ref"], caller)
        self.assertEqual(code, 0, accepted)
        self.assertIn("retire=reserved", accepted)
        self.assertNotIn("retired=true", accepted)
        self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertEqual(len(self._lineage_rows("w1:p2")), 1)
        retire, = self.store.list(kinds={"retire"})
        self.assertEqual(retire["intent"]["requester"]["session_id"], "first-session")
        self.assertEqual(retire["state"], "pending")

    def test_acceptance_replay_ignores_its_own_peer_reply_but_keeps_new_work(self):
        from session_tidy import record_prompt_display, record_prompt_origin, mark_prompt_source

        observed = mock.patch.object(self.steward, "_retire_subject_state", return_value="same")
        observed.start()
        self.addCleanup(observed.stop)
        self._write_source_card("진행 중: 최신 카드", prompt_seq=0)
        with mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "w1:p2"])
        self.assertEqual(code, 0, (lines, stderr))
        row, = self._pending_handoffs()
        caller = (self.tidy._pane_seat_of("w1:p2"), "codex", "successor")
        with mock.patch.object(self.steward, "reserve_handoff_retire", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.runner.accept_handoff(row["ref"], caller)
        row = peer_message._read_pending(row["ref"])
        reply = peer_message._read_pending(row["acceptance"]["reply_ref"])

        def receive(text):
            harness, sid = "claude", "predecessor"
            now = self.tidy.now_epoch()
            peer_message.receive_peer_message(text, row["from"])
            sequence = self.tidy.bump_prompt_seq(self.p_seat, harness, sid, now)
            origin = peer_message.prompt_origin(text, harness, sid)
            self.assertTrue(record_prompt_origin(self.p_seat, harness, sid, sequence, origin))
            mark_prompt_source(self.p_seat, harness, sid, sequence, "peer")
            record_prompt_display(self.p_seat, harness, sid, sequence, text, now)

        receive(reply["text"])
        acceptance = self.runner.resume_handoff_acceptance(row["ref"], steward=self.steward)
        self.assertTrue(acceptance.get("retire_id"), acceptance)
        self.assertFalse(acceptance["settled"])
        for sender, reason in ((reply["from"], ""),  # the successor's own words, whatever they are, are known to it
                               ({"harness": "codex", "session_id": "third"}, "handoff-context-carrying")):
            text, _ = peer_message.prepare_peer_message(
                "[handoff] a separate instruction", sender, row["from"], defer=True)
            receive(text)
            self.assertEqual(self.runner._handoff_context_deferral(row, row["handoff"]), reason)

    def test_courier_uses_the_late_codex_sid_and_refuses_a_reused_pane(self):
        import session_shell
        from dispatch_contract import process_start_ticks

        self._write_source_card("진행 중: 후임의 첫 카드", prompt_seq=0)
        self.successor_sid = None
        successor = self.identities[self.successor_pane]
        foreground = {"pid": os.getpid(), "start": process_start_ticks(os.getpid())}
        successor["foreground"] = foreground
        with mock.patch.object(session_shell, "deliver_pending", return_value={"ok": False, "hold": "busy"}), \
             mock.patch.object(self.tidy, "resolve_caller", return_value=(self.p_seat, "claude", "predecessor")), \
             mock.patch.object(self.steward, "_current_session_identity", return_value=("predecessor", "claude")):
            code, lines, stderr = self._run(["handoff", "w1:p2"])
        self.assertEqual(code, 0, (lines, stderr))
        self.assertIn("prompted=queued", lines[-2])
        row, = self._pending_handoffs()
        duty = self.store.get("message-" + row["ref"])
        recipient = {"harness": "codex", "session_id": "first-session"}
        self.successor_sid = successor["session_id"] = recipient["session_id"]
        successor["foreground"] = dict(foreground, start="999")
        with mock.patch.object(peer_message, "deliver_pending_codex") as queue:
            self.steward._resume_message_obligation(duty, self.store)
            queue.assert_not_called()
        self.assertIsNone(peer_message.pending_delivery_recipient(peer_message._read_pending(row["ref"])))
        self.assertEqual(self.store.get(duty["id"])["observation"]["reason"], "target-process-changed")

        def deliver(ref, **_options):
            current = peer_message._read_pending(ref)
            self.assertEqual(current["handoff"]["successor"]["session_id"], recipient["session_id"])
            peer_message.receive_peer_message(current["text"], recipient)
            return {"status": "received"}

        successor["foreground"] = foreground
        binding = {"native_pid": foreground["pid"], "native_start": foreground["start"]}
        with mock.patch.object(peer_message, "_first_input_process_is_current", return_value=True), \
             mock.patch.object(self.steward, "_current_shell_binding", return_value=(binding, "")), \
             mock.patch.object(self.steward, "_codex_shell_start_gate", return_value=False), \
             mock.patch.object(peer_message, "deliver_pending_codex", side_effect=deliver) as queue:
            self.steward._resume_message_obligation(self.store.get(duty["id"]), self.store)
            self.steward._resume_message_obligation(self.store.get(duty["id"]), self.store)
            self.assertEqual(queue.call_count, 1)
        self.assertEqual(self.store.get(duty["id"])["state"], "complete")
        self.assertEqual(len(self._pending_handoffs()), 1)

    def test_other_harness_pairs_record_the_same_source_retire_row(self):
        cases = (("codex", "claude", "w2:p1", "w2:p2", "cx-old", "cl-new"),
                 ("opencode", "codex", "w3:p1", "w3:p2", "oc-old", "cx-new"),
                 ("claude", "opencode", "w4:p1", "w4:p2", "cl-old", "oc-new"))
        for index, (p_harness, s_harness, p_pane, s_pane, p_sid, s_sid) in enumerate(cases):
            with self.subTest(predecessor=p_harness, successor=s_harness):
                self.identities[p_pane] = {"harness": p_harness, "session_id": p_sid,
                                           "name": "old", "pane": p_pane, "server": "default",
                                           "foreground": {"pid": 31 + index, "start": str(301 + index)}}
                self.identities[s_pane] = {"harness": s_harness, "session_id": s_sid,
                                           "name": "new", "pane": s_pane, "server": "default",
                                           "foreground": {"pid": 41 + index, "start": str(401 + index)}}
                self.states[p_pane] = self.states[s_pane] = "idle"
                p_seat = self.tidy.session_seat(
                    self.tidy._pane_seat_of(p_pane), p_harness, p_sid)
                self.tidy.record_event(p_seat, p_harness, p_sid, "start", source="startup",
                                       cwd=str(self.tmp_root))
                self._write_source_card("진행 중: 카드", prompt_seq=0,
                                        harness=p_harness, sid=p_sid, pane=p_pane)
                self._register_job(parent_sid=p_sid, parent_harness=p_harness,
                                   attempt=f"att-pair-{index}")
                self.successor_pane, self.successor_sid = s_pane, s_sid
                with mock.patch.object(self.tidy, "_lineage_transcript",
                                       return_value={"path": None, "status": "missing"}), \
                     mock.patch.object(self.steward, "cmd_prompt",
                                       side_effect=self._fake_prompt):
                    code, lines, stderr = self._run(
                        ["handoff", "--from", p_pane, "--kind", s_harness])
                self.assertEqual(code, 0, (lines, stderr))
                self.assertIn(f"source={p_harness}:{p_sid[:8]}", lines[-1])
                self.assertIn("lineage=at-accept", lines[-1])
                self.assertEqual(self._lineage_rows(s_pane), [])
                row, = [r for r in self._pending_handoffs() if r["from"]["session_id"] == p_sid]
                accepted, code = self.runner.accept_handoff(
                    row["ref"], (self.tidy._pane_seat_of(s_pane), s_harness, s_sid))
                self.assertEqual(code, 0, accepted)
                ledger = self._lineage_rows(s_pane)
                self.assertEqual(len(ledger), 1)
                self.assertEqual(ledger[0]["from"], {"harness": p_harness, "sid": p_sid})
                self.assertEqual((ledger[0]["harness"], ledger[0]["sid"]), (s_harness, s_sid))

    def test_closed_source_reports_target_not_found_and_writes_nothing(self):
        self.identities.pop("w1:p1")
        before_pending = len(self._pending_handoffs())
        with mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 5, (lines, stderr))
        self.assertIn("prompted=false reason=target-not-found", lines[-1])
        self.assertEqual(self.start_calls, [])
        self.assertEqual(self.bodies, [])
        self.assertEqual(self._lineage_rows("w1:p2"), [])
        self.assertEqual(len(self._pending_handoffs()), before_pending)

    def test_already_handed_off_source_keeps_the_existing_not_holder_result(self):
        self._register_job()
        card = self._write_source_card("진행 중: 카드", prompt_seq=0)
        prior = self.handover.record_retire_handover(
            "predecessor", "claude", "other", "codex", jobs=self.jobs_path,
            successor_seat=self.tidy._pane_seat_of("w1:p9"))
        self.assertIsNotNone(prior)
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 5, (lines, stderr))
        self.assertTrue(lines[-1].startswith("started=false pane=-"), lines[-1])  # no second window
        self.assertEqual(self.start_calls, [])
        self.assertIn("prompted=false reason=handoff-source-not-holder", lines[-1])
        self.assertIn("lineage=none", lines[-1])
        self.assertEqual(self._pending_handoffs(), [])
        self.assertEqual(self._pending_count(), 0)
        self.assertEqual(self.bodies, [])
        self.assertEqual(self.tidy.read_latest_card(self.p_seat)["generation"],
                         card["generation"])
        self.assertEqual(self._lineage_rows("w1:p2"), [])
        self.assertEqual(len(self._lineage_rows("w1:p9")), 1)

    def test_sidless_human_supervisor_records_only_an_informational_relay(self):
        self.steward._current_session_identity.return_value = ("", "unknown")
        self._register_job()
        self._write_source_card("진행 중: 카드", prompt_seq=0)
        with mock.patch.object(self.tidy, "_lineage_transcript",
                               return_value={"path": None, "status": "missing"}), \
             mock.patch.object(self.steward, "cmd_prompt", side_effect=self._fake_prompt):
            code, lines, stderr = self._run(["handoff", "--from", "w1:p1", "--kind", "codex"])
        self.assertEqual(code, 0, (lines, stderr))
        row = self._pending_handoffs()[0]
        self.assertEqual(row["handoff"]["relayed_by"],
                         {"harness": "unknown", "session_id": None})
        self.assertEqual((row["from"]["harness"], row["from"]["session_id"]),
                         ("claude", "predecessor"))


class PendingLockLifetimeTest(_TmpRootMixin, unittest.TestCase):
    def lock_path(self, key):
        return peer_message._pending_dir() / (".lock-" + key)

    @staticmethod
    @contextlib.contextmanager
    def _old_pending_lock(key):
        """Literal copy of the pre-change pending_lock body."""
        if not isinstance(key, str) or not peer_message.re.fullmatch(r"[a-z0-9-]{1,80}", key):
            raise ValueError("peer-pending-lock-key-invalid")
        path = peer_message._pending_dir() / (".lock-" + key)
        fd = peer_message.os.open(path, peer_message.os.O_RDWR | peer_message.os.O_CREAT |
                                  peer_message.os.O_NOFOLLOW | peer_message.os.O_NONBLOCK, 0o600)
        try:
            info = peer_message.os.fstat(fd)
            if (not peer_message.stat.S_ISREG(info.st_mode) or info.st_uid != peer_message.os.geteuid()
                    or info.st_mode & 0o077):
                raise ValueError("peer-pending-lock-unsafe")
            peer_message.fcntl.flock(fd, peer_message.fcntl.LOCK_EX | peer_message.fcntl.LOCK_NB)
            yield
        finally:
            peer_message.os.close(fd)

    def test_t1_prepare_directory_is_removed_after_normal_and_body_exception(self):
        path = self.lock_path("prepare-t1")
        with peer_message.pending_lock("prepare-t1"):
            self.assertTrue(path.is_dir())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertFalse(path.exists())
        with self.assertRaisesRegex(RuntimeError, "body"):
            with peer_message.pending_lock("prepare-t1"):
                raise RuntimeError("body")
        self.assertFalse(path.exists())

    def test_t2_ref_lock_remains_0600_regular_file(self):
        path = self.lock_path("a" * 32)
        with peer_message.pending_lock("a" * 32):
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertTrue(path.is_file())

    def test_t3_existing_regular_file_is_shared_and_preserved(self):
        path = self.lock_path("prepare-existing")
        path.touch(mode=0o600)
        before = path.stat()
        old_fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(old_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                with peer_message.pending_lock("prepare-existing"):
                    pass
        finally:
            os.close(old_fd)
        with peer_message.pending_lock("prepare-existing"):
            self.assertEqual((path.stat().st_dev, path.stat().st_ino), (before.st_dev, before.st_ino))
            with self.assertRaises(BlockingIOError):
                with self._old_pending_lock("prepare-existing"):
                    pass
        self.assertTrue(path.is_file())

    def test_t4_old_writer_hits_directory_before_flock(self):
        path = self.lock_path("prepare-old")
        seen = []
        real_flock = fcntl.flock
        with peer_message.pending_lock("prepare-old"):
            with mock.patch.object(fcntl, "flock", side_effect=lambda *a: (seen.append(a), real_flock(*a))[1]):
                with self.assertRaises(IsADirectoryError):
                    with self._old_pending_lock("prepare-old"):
                        pass
        self.assertEqual(seen, [])

    def test_t5_empty_and_sigkill_directory_residue_is_reclaimed(self):
        import multiprocessing
        # Local targets need fork; Python 3.14 defaults to forkserver.
        multiprocessing = multiprocessing.get_context("fork")
        path = self.lock_path("prepare-residue")
        path.mkdir(mode=0o700)
        with peer_message.pending_lock("prepare-residue"):
            self.assertTrue(path.is_dir())
        self.assertFalse(path.exists())

        child_path = self.lock_path("prepare-killed")
        ready = multiprocessing.Event()
        def hold_until_killed():
            with peer_message.pending_lock("prepare-killed"):
                ready.set()
                time.sleep(10)
        proc = multiprocessing.Process(target=hold_until_killed)
        proc.start()
        self.assertTrue(ready.wait(2), "holder did not acquire lock")
        proc.kill(); proc.join(2)
        self.assertFalse(proc.is_alive(), "SIGKILL holder did not exit")
        self.assertNotEqual(proc.exitcode, 0)
        with peer_message.pending_lock("prepare-killed"):
            pass
        self.assertFalse(child_path.exists())

    def test_t6_open_disappearance_and_identity_race_are_busy(self):
        path = self.lock_path("prepare-race")
        real_open = os.open
        def disappear_on_open(name, flags, *args, **kwargs):
            if os.fspath(name) == str(path):
                path.rmdir()
                raise FileNotFoundError(errno.ENOENT, "gone", str(path))
            return real_open(name, flags, *args, **kwargs)
        with mock.patch.object(os, "open", side_effect=disappear_on_open):
            with self.assertRaises(BlockingIOError):
                with peer_message.pending_lock("prepare-race"):
                    pass
        self.assertFalse(path.exists())

        successor = self.lock_path("prepare-successor")
        replaced = []
        real_flock = fcntl.flock
        def replace_after_open(fd, operation):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and successor.exists():
                old = successor.stat()
                successor.rmdir(); successor.mkdir(mode=0o700)
                replaced.append((old.st_ino, successor.stat().st_ino))
            return real_flock(fd, operation)
        # Instrument only the key directory fd; the pending-dir probe remains real.
        with mock.patch.object(fcntl, "flock", side_effect=replace_after_open):
            with self.assertRaises(BlockingIOError):
                with peer_message.pending_lock("prepare-successor"):
                    pass
        self.assertTrue(successor.is_dir())
        successor.rmdir()

    def test_t7_nested_same_key_busy_other_key_independent(self):
        with peer_message.pending_lock("prepare-a"):
            with self.assertRaises(BlockingIOError):
                with peer_message.pending_lock("prepare-a"):
                    pass
            with peer_message.pending_lock("prepare-b"):
                self.assertTrue(self.lock_path("prepare-b").is_dir())

    def test_t8_unsafe_directory_and_fifo_are_unchanged(self):
        path = self.lock_path("prepare-wide")
        path.mkdir(mode=0o755); path.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "peer-pending-lock-unsafe"):
            with peer_message.pending_lock("prepare-wide"):
                pass
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
        path.rmdir()
        fifo = self.lock_path("prepare-fifo")
        os.mkfifo(fifo, 0o600)
        before = fifo.lstat()
        with self.assertRaisesRegex(ValueError, "peer-pending-lock-unsafe"):
            with peer_message.pending_lock("prepare-fifo"):
                pass
        after = fifo.lstat()
        self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))

        owned = self.lock_path("prepare-uid")
        owned.mkdir(mode=0o700)
        real_fstat = os.fstat
        def foreign_owner(fd):
            info = real_fstat(fd)
            if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (
                    owned.stat().st_dev, owned.stat().st_ino):
                values = list(info)
                values[4] = info.st_uid + 1
                return os.stat_result(values)
            return info
        with mock.patch.object(os, "fstat", side_effect=foreign_owner):
            with self.assertRaisesRegex(ValueError, "peer-pending-lock-unsafe"):
                with peer_message.pending_lock("prepare-uid"):
                    pass
        self.assertTrue(owned.is_dir())
        owned.rmdir()

    def test_t9_probe_unsupported_falls_back_and_probe_contention_selects_directory(self):
        probe = peer_message._pending_dir()
        real_flock = fcntl.flock
        def unsupported(fd, operation):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and os.fstat(fd).st_ino == probe.stat().st_ino:
                raise OSError(errno.EBADF, "probe unsupported")
            return real_flock(fd, operation)
        path = self.lock_path("prepare-fallback")
        with mock.patch.object(fcntl, "flock", side_effect=unsupported):
            with peer_message.pending_lock("prepare-fallback"):
                self.assertTrue(path.is_file())
        self.assertTrue(path.is_file())

        def probe_busy(fd, operation):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and os.fstat(fd).st_ino == probe.stat().st_ino:
                raise BlockingIOError(errno.EAGAIN, "probe busy")
            return real_flock(fd, operation)
        with mock.patch.object(fcntl, "flock", side_effect=probe_busy):
            with peer_message.pending_lock("prepare-probe-busy"):
                self.assertTrue(self.lock_path("prepare-probe-busy").is_dir())

    def test_t10_key_flock_error_propagates_and_later_acquisition_reclaims(self):
        probe = peer_message._pending_dir()
        path = self.lock_path("prepare-enolck")
        real_flock = fcntl.flock
        def key_failure(fd, operation):
            info = os.fstat(fd)
            if stat.S_ISDIR(info.st_mode) and info.st_ino != probe.stat().st_ino:
                raise OSError(errno.ENOLCK, "key lock unavailable")
            return real_flock(fd, operation)
        with mock.patch.object(fcntl, "flock", side_effect=key_failure):
            with self.assertRaises(OSError) as caught:
                with peer_message.pending_lock("prepare-enolck"):
                    pass
        self.assertEqual(caught.exception.errno, errno.ENOLCK)
        self.assertTrue(path.is_dir())
        with peer_message.pending_lock("prepare-enolck"):
            pass
        self.assertFalse(path.exists())

    def test_t11_deferred_prepare_deduplicates_and_leaves_no_lock(self):
        sender = {"harness": "claude", "session_id": "sender"}
        recipient = {"harness": "claude", "session_id": "recipient"}
        first = peer_message.prepare_peer_message("same body", sender, recipient, defer=True)
        second = peer_message.prepare_peer_message("same body", sender, recipient, defer=True)
        self.assertEqual(first[1], second[1])
        self.assertTrue(peer_message._read_pending(first[1]))
        self.assertEqual(list(peer_message._pending_dir().glob(".lock-prepare-*")), [])

    def test_t11b_deferred_prepare_is_busy_when_its_directory_is_held(self):
        sender = {"harness": "claude", "session_id": "sender"}
        recipient = {"harness": "claude", "session_id": "recipient"}
        body = "busy body"
        body_hash = hashlib.sha256(body.encode()).hexdigest()
        key_data = json.dumps([[sender["harness"], sender["session_id"], None, None],
                               [recipient["harness"], recipient["session_id"], None, None],
                               body_hash], ensure_ascii=False)
        key = "prepare-" + hashlib.sha256(key_data.encode()).hexdigest()
        with peer_message.pending_lock(key):
            with self.assertRaises(BlockingIOError):
                peer_message.prepare_peer_message(body, sender, recipient, defer=True)

    def test_t13_release_window_cannot_be_reopened_by_protocol_writers(self):
        # Between the release identity check and rmdir, a new writer is busy and an
        # old writer fails before flock, so neither can swap the held directory.
        # Only an outside deletion could, and that would split file locks as well.
        path = self.lock_path("prepare-release")
        real_rmdir, real_flock = os.rmdir, fcntl.flock
        seen, old_flocks = [], []
        def contend_then_remove(target):
            if os.fspath(target) == str(path):
                with self.assertRaises(BlockingIOError):
                    with peer_message.pending_lock("prepare-release"):
                        pass
                counted = lambda *a: (old_flocks.append(a), real_flock(*a))[1]
                with mock.patch.object(fcntl, "flock", side_effect=counted):
                    with self.assertRaises(IsADirectoryError):
                        with self._old_pending_lock("prepare-release"):
                            pass
                current = path.lstat()
                seen.append((current.st_dev, current.st_ino))
            return real_rmdir(target)
        with mock.patch.object(os, "rmdir", side_effect=contend_then_remove):
            with peer_message.pending_lock("prepare-release"):
                holder = path.lstat()
        self.assertEqual(seen, [(holder.st_dev, holder.st_ino)])
        self.assertEqual(old_flocks, [])
        self.assertFalse(path.exists())

    def test_t14_ref_lock_retries_when_its_file_is_replaced_before_flock(self):
        # The history prune unlinks a rowless ref lock while holding it. A locker
        # that opened the old file first must not end up holding that unlinked
        # inode while the next opener locks the new file at the same path.
        key = "d" * 32
        path = self.lock_path(key)
        path.touch(mode=0o600)
        real_flock = fcntl.flock
        key_flocks, replaced = [], []

        def replace_before_first_flock(fd, operation):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and operation & fcntl.LOCK_EX:
                key_flocks.append(info.st_ino)
                if not replaced:
                    path.unlink()
                    path.touch(mode=0o600)
                    replaced.append(path.stat().st_ino)
            return real_flock(fd, operation)

        with mock.patch.object(fcntl, "flock", side_effect=replace_before_first_flock):
            with peer_message.pending_lock(key):
                other = os.open(path, os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        real_flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(other)
        self.assertEqual(len(replaced), 1)
        self.assertEqual(len(key_flocks), 2)
        self.assertEqual(key_flocks[1], replaced[0])
        self.assertTrue(path.is_file())

    def test_t12_short_mixed_multiprocess_old_and_new_writers(self):
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        keys = ["prepare-mix-a", "prepare-mix-b", "prepare-mix-c"]
        for key in keys[:2]:
            self.lock_path(key).mkdir(mode=0o700)
        self.lock_path(keys[2]).touch(mode=0o600)
        barrier = ctx.Barrier(4)
        queue = ctx.Queue()
        key_dirs = {(p.stat().st_dev, p.stat().st_ino) for p in
                    (self.lock_path(key) for key in keys[:2])}

        def worker(old, worker_id):
            real_flock = fcntl.flock
            old_directory_calls = [0]
            def observed_flock(fd, operation):
                info = os.fstat(fd)
                if old and stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) in key_dirs:
                    old_directory_calls[0] += 1
                return real_flock(fd, operation)
            fcntl.flock = observed_flock
            successes = 0
            overlaps = 0
            try:
                barrier.wait(timeout=2)
                for i in range(24):
                    if old:
                        key = keys[2] if i % 2 == 0 else keys[(i + worker_id) % 2]
                    else:
                        key = keys[2] if i % 2 == 1 else keys[(i + worker_id) % 2]
                    try:
                        lock = self._old_pending_lock(key) if old else peer_message.pending_lock(key)
                        with lock:
                            marker = peer_message._pending_dir() / (".overlap-" + key)
                            try:
                                fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                            except FileExistsError:
                                overlaps += 1
                                continue
                            try:
                                os.write(fd, str(worker_id).encode())
                                time.sleep(0.001)
                                successes += 1
                            finally:
                                os.close(fd)
                                marker.unlink()
                    except BlockingIOError:
                        pass
                    except IsADirectoryError:
                        pass
            except BaseException as exc:
                queue.put((worker_id, "error", repr(exc)))
            else:
                queue.put((worker_id, successes, overlaps, old_directory_calls[0]))
            finally:
                fcntl.flock = real_flock

        procs = [ctx.Process(target=worker, args=(worker_id < 2, worker_id)) for worker_id in range(4)]
        started = time.monotonic()
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(5)
        timed_out = [proc.pid for proc in procs if proc.is_alive()]
        for proc in procs:
            if proc.is_alive():
                proc.terminate(); proc.join(1)
        self.assertEqual(timed_out, [], "worker join timeout")
        self.assertTrue(all(proc.exitcode == 0 for proc in procs))
        results = [queue.get(timeout=1) for _ in procs]
        self.assertFalse([r for r in results if len(r) == 3 and r[1] == "error"], results)
        self.assertEqual(sum(r[2] for r in results if len(r) == 4), 0, results)
        self.assertEqual(sum(r[3] for r in results if len(r) == 4 and r[0] < 2), 0, results)
        self.assertGreater(sum(r[1] for r in results if len(r) == 4 and r[0] < 2), 0, results)
        self.assertGreater(sum(r[1] for r in results if len(r) == 4 and r[0] >= 2), 0, results)
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
