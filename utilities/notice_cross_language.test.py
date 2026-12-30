#!/usr/bin/env python3
"""A notice sent in one language is matched by a reader set to the other.

Each case renders through the producer's render function, then asks the real matcher under the
other language, so a matcher that renders again in its own language fails here whether or not it
names a heading constant."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import codex_queue_delivery  # noqa: E402
import dispatch_completion_join as join  # noqa: E402
import dispatch_pending_delivery as pending  # noqa: E402
import dispatch_recipient_receipt as recipient_receipt  # noqa: E402
import dispatch_session_sweep as sweep  # noqa: E402
import human_gate_receipt  # noqa: E402
import session_notice  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


courier = _load("cross_language_courier", HERE / "codex-managed-completion.py")
native = _load("cross_language_native_fixture", HERE / "codex_queue_delivery.test.py")

SESSION = "thread-cross-language"
PAIRS = (("en", "ko"), ("ko", "en"))
NOTICE_KINDS = ("supervision", "human-gate", "notice")
HARNESS = {"codex-native-queue": "codex", "opencode-turn": "opencode", "claude-parent-runtime": "claude"}


def language(name):
    return mock.patch.dict(os.environ, {"FLEET_NOW_LANG": name})


class CrossLanguage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def fresh(self):
        root = Path(tempfile.mkdtemp(dir=self.base))
        (root / "jobs.log").touch()
        return root

    def receipt(self, root, kind, delivery_id):
        jobs = root / "jobs.log"
        if kind == "supervision":
            return {"schema_version": 1, "kind": "supervision", "state": "attention",
                    "owner_attempt_id": "att-owner", "monitored_attempt_ids": ["att-owner"],
                    "recipient_thread_id": SESSION, "sealed_batch_id": "batch-exact",
                    "job_registry": str(jobs), "reason": "join-deadline",
                    "responsible": "supervision-controller", "required_action": "inspect-recovery",
                    "pending_delivery_id": delivery_id, "obligation_revision": "1"}
        if kind == "human-gate":
            journal = human_gate_receipt.expected_journal_path(jobs, "rt-x")
            journal.parent.mkdir(parents=True, exist_ok=True)
            for path in (root / "route.json", root / "interview.json", journal):
                path.write_text("{}\n")
            return human_gate_receipt.make_receipt(
                route_file=root / "route.json", route={"route_id": "rt-x", "route_hash": "sha256:" + "a" * 64},
                route_node="execute", gate="frame-review", gate_epoch=1, owner_attempt_id="att-owner",
                sealed_batch_id="batch-exact", jobs=jobs, recipient_thread_id=SESSION,
                recipient_epoch=1, artifact_path=root / "interview.json", release_authority="depth-0",
                interview=False, questions=0, pending_delivery_id=delivery_id)

    def record(self, kind, carrier):
        """One stored delivery of ``kind`` for ``SESSION`` on ``carrier``."""
        root, delivery_id = self.fresh(), "delivery-" + "a" * 32
        if kind == "notice":
            with mock.patch("peer_obligations.ensure_normal_runner", return_value=False), \
                 mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False):
                return root, session_notice.notify(
                    HARNESS[carrier], SESSION, key="compute-run:a", subject="compute run", text="run a failed",
                    required_action="report-to-user", jobs=root / "jobs.log")
        receipt = self.receipt(root, kind, delivery_id)
        record = pending.create(
            root, recipient_kind=carrier, recipient_key=SESSION, delivery_id=delivery_id,
            session_generation="1", session_generation_supported="1", attempt_ids=["att-owner"],
            parent_attempt_id="att-owner", route_id="rt-x", route_node="execute", receipt=receipt,
            receipt_digest=pending._canonical_receipt_digest(receipt),
            row_revisions={"att-owner": "batch-exact"})
        return root, record

    def completion(self, carrier, action="advance-completed", count=1):
        """Finished runtime-v1 owners, the completion whose follow-up line is translated."""
        root = self.fresh()
        jobs = root / "jobs.log"
        route = root / "route.json"
        route.write_text(json.dumps({"route_id": "rt-x", "capability": "autopilot-code",
                                     "artifact_root": str(root)}))
        records = []
        rows = []
        for index in range(count):
            attempt, delivery_id = f"att-owner-{index}", "delivery-" + f"{index + 1:032x}"
            meta = {"attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
                    "execution_surface": "registered-headless", "registered_worker": "1",
                    "attempt_id": attempt, "parent_attempt_id": "att-parent", "note": "",
                    "worker_type": "owner", "workflow_completion": "runtime-v1",
                    "owner_route_file": str(route), "parent_sid": SESSION,
                    "parent_harness": HARNESS[carrier]}
            rows.append("2026-12-22T00:00:00Z\tdone\t/repo\t/wt\ttask\t"
                        + ",".join(f"{key}={value}" for key, value in meta.items()) + "\n")
            receipt = {"schema_version": 2, "state": "ready", "delivery_classification": "success",
                       "job_registry": str(jobs), "children": [
                           {"attempt_id": attempt, "status": "done", "required_action": action,
                            "readiness": "ready", "reason": "registry-closed",
                            "delivery_classification": "success"}]}
            records.append(pending.create(
                root, recipient_kind=carrier, recipient_key=SESSION, delivery_id=delivery_id,
                session_generation="1", session_generation_supported="1", attempt_ids=[attempt],
                parent_attempt_id="att-parent", route_id="rt-x", route_node="_owner", receipt=receipt,
                receipt_digest=pending._canonical_receipt_digest(receipt),
                row_revisions={attempt: "revision"}))
        jobs.write_text("".join(rows))
        return root, records

    def view(self, root, record):
        """``record`` as a carrier shows it: claimed once, as before any real delivery."""
        record = pending.read(root, SESSION, record["delivery_id"])
        if not record.get("attempts"):
            record = pending.claim(root, SESSION, record["delivery_id"], claim_owner="carrier",
                                   lease_seconds=30, require_generation_proof=False, jobs=root / "jobs.log")
        identity = pending.received_ack_identity(record, SESSION, record["delivery_id"])
        return sweep.carrier_view(root, record, SESSION, identity)

    # -- Codex native queue: the notice courier --------------------------------------

    def watcher(self, root, socket):
        return courier.NoticeWatcher(
            SimpleNamespace(queue_socket=socket, jobs=root / "jobs.log", parent_session_id=SESSION,
                            sealed_batch_id="batch-exact", interval=0.1), {"att-owner"}, capability=None)

    def accepted_send(self, kind, sent):
        """A notice the courier already handed to the queue, worded in ``sent``."""
        root, record = self.record(kind, "codex-native-queue")
        claimed = pending.claim(root, SESSION, record["delivery_id"], claim_owner="old",
                                lease_seconds=30, require_generation_proof=True,
                                live_recipient_generation=(SESSION, "1"), jobs=root / "jobs.log")
        identity = pending.submission_fence_identity(claimed, SESSION)
        for step in (pending.prepare_submission_fence, pending.record_submission_accepted):
            step(root, SESSION, record["delivery_id"], claim_owner="old", expected_identity=identity)
        path = pending.record_path(root, SESSION, record["delivery_id"])
        raw = json.loads(path.read_text())
        raw["claim_deadline_ns"] = time.monotonic_ns() - 1
        path.write_text(json.dumps(raw))
        record = pending.read(root, SESSION, record["delivery_id"])
        with language(sent):
            body = self.watcher(root, root / "unused.sock")._native_notice_text(record, SESSION)[0]
        return root, record, body

    def history(self, entries):
        return native.native_fixture(Path(tempfile.mkdtemp(dir=self.base)), thread_id=SESSION,
                                     entries=entries)[1]

    def test_a_consumed_notice_is_acknowledged(self):
        for kind in NOTICE_KINDS:
            for sent, read in PAIRS:
                with self.subTest(kind=kind, sent=sent, read=read):
                    root, record, body = self.accepted_send(kind, sent)
                    socket = self.history([{
                        "turn_id": "turn-1", "item_id": "item-1", "item_type": "userMessage", "ordinal": 1,
                        "item": {"type": "userMessage", "id": "item-1", "clientId": record["delivery_id"],
                                 "content": [{"type": "text", "text": body}]}}])
                    with language(read):
                        self.assertTrue(self.watcher(root, socket)._historical_notice_receipt(record, SESSION))
                    self.assertEqual(pending.read(root, SESSION, record["delivery_id"])["state"], "acked")

    def test_a_notice_is_known_by_its_marker_whatever_it_would_say_now(self):
        """Also a reworded one; never another record's marker, a person's paste, or one not read yet."""
        def item(client_id, text):
            return [{"turn_id": "turn-1", "item_id": "item-1", "item_type": "userMessage", "ordinal": 1,
                     "item": {"type": "userMessage", "id": "item-1", "clientId": client_id,
                              "content": [{"type": "text", "text": text}]}}]

        for kind in NOTICE_KINDS:
            root, record, body = self.accepted_send(kind, "en")
            other = body[:-4] + ("0000" if not body.endswith("0000") else "1111")
            state = lambda: pending.read(root, SESSION, record["delivery_id"])["state"]
            before = state()
            with self.subTest(kind=kind), \
                 mock.patch.object(courier.notice_receipt, "native_text", return_value="Wording of a later release."):
                for entries in ([], item("01a2ba0e-471f-73f1-8d3e-a795c203b8db", body)):
                    self.assertFalse(self.watcher(root, self.history(entries))._historical_notice_receipt(record, SESSION))
                for text in (other, body.rsplit("\n", 1)[0]):
                    with self.assertRaisesRegex(codex_queue_delivery.QueueDeliveryError, "queue-peer-history-conflict"):
                        self.watcher(root, self.history(item(record["delivery_id"], text)))._historical_notice_receipt(
                            record, SESSION)
                self.assertEqual(state(), before)
                self.assertTrue(self.watcher(root, self.history(item(record["delivery_id"], body)))
                                ._historical_notice_receipt(record, SESSION))
                self.assertEqual(state(), "acked")

    def test_a_queued_notice_is_recognized_and_never_added_again(self):
        for kind in NOTICE_KINDS:
            for sent, read in PAIRS:
                with self.subTest(kind=kind, sent=sent, read=read):
                    root, record, body = self.accepted_send(kind, sent)
                    item = {"id": "q1", "clientUserMessageId": record["delivery_id"],
                            "input": [{"type": "text", "text": body}]}
                    results = []
                    send = codex_queue_delivery.send_at_least_once

                    def observed(*args, **kwargs):
                        results.append(send(*args, **kwargs))
                        return results[-1]

                    watcher = self.watcher(root, self.history([]))
                    with language(read), \
                         mock.patch.object(courier.notice_receipt, "validate_pending_record"), \
                         mock.patch.object(courier, "queue_target", return_value=SESSION), \
                         mock.patch.object(session_notice, "validate_pending_record"), \
                         mock.patch.object(codex_queue_delivery, "list_queue", return_value=[item]), \
                         mock.patch.object(codex_queue_delivery, "_start_interrupted_owned_item",
                                           return_value=False), \
                         mock.patch.object(codex_queue_delivery, "send_at_least_once", side_effect=observed):
                        watcher._one(pending.record_path(root, SESSION, record["delivery_id"]))
                    # An ordinary notice an older watcher queued is only looked for in the history.
                    self.assertEqual([(r["status"], r["already_pending"]) for r in results],
                                     [] if kind == "notice" else [("queued", True)])

    # -- OpenCode history, Claude's marker-free feedback, a prompt that is the delivery ----

    def test_an_opencode_history_body_is_rebuilt(self):
        cases = {kind: lambda kind=kind: self.record(kind, "opencode-turn") for kind in NOTICE_KINDS}
        for name, action in (("completion", "advance-completed"), ("gate-child", "human-gate:frame-review")):
            def make(action=action):
                root, records = self.completion("opencode-turn", action=action)
                return root, records[0]
            cases[name] = make
        for kind, make in cases.items():
            for sent, read in PAIRS:
                with self.subTest(kind=kind, sent=sent, read=read):
                    root, record = make()
                    with language(sent):
                        body = sweep.delivery_context([(root, [self.view(root, record)])])
                    messages = [{"info": {"sessionID": SESSION, "role": "user"},
                                 "parts": [{"type": "text", "text": body}]}]
                    with language(read):
                        found = sweep._opencode_delivery_expectations([root], "opencode-turn", SESSION, messages)
                        self.assertEqual([item["text"] for item in found], [body])
                        if kind != "completion":  # its follow-up line comes after the receipt marker
                            self.assertEqual(recipient_receipt.bound_delivery_ids(body, SESSION, [root]),
                                             [record["delivery_id"]])

    def test_claude_marker_free_feedback_is_bound(self):
        for kind in NOTICE_KINDS:
            for sent, read in PAIRS:
                with self.subTest(kind=kind, sent=sent, read=read):
                    root, record = self.record(kind, "claude-parent-runtime")
                    with language(sent):
                        shown = sweep._bounded_receipt_text(record)
                    evidence = {"harness": "claude", "source": "claude-transcript", "session_id": SESSION,
                                "legacy_texts": ["Stop hook feedback:\n" + shown + "\n"]}
                    with language(read):
                        bound = recipient_receipt.legacy_claude_receipt_bindings(
                            root, "claude-parent-runtime", SESSION, [record], evidence)
                    self.assertEqual(list(bound), [(SESSION, record["delivery_id"])])

    # -- Codex native queue: completions ------------------------------------------------

    def test_a_waiting_completion_is_known_whole_in_either_language(self):
        for sent, read in PAIRS:
            with self.subTest(sent=sent, read=read):
                root, records = self.completion("codex-native-queue")
                receipt, jobs = records[0]["receipt"], str(root / "jobs.log")
                with language(sent):
                    single = codex_queue_delivery.native_completion_body(
                        SESSION, records, receipt, join.completion_followup_text(receipt, jobs=jobs))
                    batch = codex_queue_delivery.native_batch_unit_body(root, SESSION, records)
                with language(read):
                    for text, form in ((single, False), (batch, True)):
                        client_id = codex_queue_delivery.native_client_message_id(
                            SESSION, [record["delivery_id"] for record in records], batch=form)
                        for shown, ours in ((text, True), (text + "\nDo Y instead.", False)):
                            self.assertIs(codex_queue_delivery.wholly_ours(
                                root, SESSION, client_id, [{"type": "text", "text": shown}], receipt), ours)

    def test_a_batch_at_the_size_limit_splits_the_same_way_in_every_language(self):
        root, records = self.completion("codex-native-queue", count=2)
        size = {}
        for name in ("en", "ko"):
            size[name] = len(codex_queue_delivery.native_batch_unit_body(
                root, SESSION, records, lang=name).encode("utf-8"))
        self.assertNotEqual(size["en"], size["ko"])
        for limit in (min(size.values()), max(size.values()) - 1):
            units = {}
            for name in ("en", "ko"):
                with language(name), mock.patch.object(courier, "QUEUE_BODY_LIMIT", limit):
                    units[name] = [[member["delivery_id"] for member in members]
                                   for members, _bodies in courier._batch_units(root, SESSION, records)]
            with self.subTest(limit=limit):
                self.assertEqual(units["en"], units["ko"])

    def test_the_two_languages_really_differ_here(self):
        """Guards the cases above against passing only because nothing was translated."""
        root, record = self.record("supervision", "opencode-turn")
        completion_root, completions = self.completion("opencode-turn")
        for case_root, case in ((root, record), (completion_root, completions[0])):
            texts = []
            for name in ("en", "ko"):
                with language(name):
                    texts.append(sweep.delivery_context([(case_root, [self.view(case_root, case)])]))
            self.assertNotEqual(*texts)
            self.assertRegex(texts[1], "[가-힣]")
        with language("ko"):
            self.assertTrue(join.completion_followup_text(
                completions[0]["receipt"], jobs=str(completion_root / "jobs.log")).startswith("owner가"))


if __name__ == "__main__":
    unittest.main()
