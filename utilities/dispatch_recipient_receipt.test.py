#!/usr/bin/env python3
"""Focused tests for native receipt identity and exact settlement."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import tempfile
import json
import time
import unittest
from pathlib import Path
from unittest import mock

import dispatch_pending_delivery as pending
import dispatch_recipient_receipt as receipt


class RecipientReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="recipient-receipt-")
        self.root = Path(self.tmp.name) / "dispatch"
        self.storage = "session-original"
        self.session = "session-recipient"
        self.delivery_id = "delivery-" + "a" * 32
        body = {"kind": "supervision", "owner_attempt_id": "att-" + "b" * 28,
                "reason": "waiting", "target_attempts": ["att-" + "c" * 28]}
        self.record = pending.create(
            self.root, recipient_kind="claude-parent-runtime", recipient_key=self.storage,
            delivery_id=self.delivery_id, session_generation="g1",
            session_generation_supported="1", attempt_ids=["att-" + "c" * 28],
            parent_attempt_id="att-" + "b" * 28, route_id="route-test", route_node="execute",
            receipt=body, receipt_digest=pending._canonical_receipt_digest(body),
            row_revisions={"att-" + "c" * 28: "rev-1"})

    def tearDown(self):
        self.tmp.cleanup()

    CLAUDE_REPLY = {"type": "assistant", "sessionId": "session-recipient",
                    "message": {"id": "msg-1", "model": "claude-fixture", "content": [{"type": "text", "text": "ok"}]}}
    OPENCODE_REPLY = {"info": {"sessionID": "session-recipient", "role": "assistant"},
                      "parts": [{"type": "text", "text": "ok"}]}

    def _in_the_conversation(self):
        """This record's delivery in each shape Claude Code's transcript keeps one (2.1.325-2.1.354)."""
        import dispatch_session_sweep as sweep
        marker = receipt.receipt_marker(self.record, self.storage)
        sent = sweep.COMPLETION_DELIVERY_HEADER + "\n- done\n" + marker
        copy = sent + "\n\n(runtime-from: runtime [?] Hearting runtime ; ref=" + "a" * 32 + ")"
        said = lambda content, **more: {"type": "user", "sessionId": self.session,  # noqa: E731
                                        "message": {"content": content}, **more}
        hook = lambda event, text: {"type": "attachment", "sessionId": self.session, "attachment": {  # noqa: E731
            "type": "hook_additional_context", "hookEvent": event, "content": [text]}}
        block = "<task-notification><summary>Stop hook feedback</summary></task-notification>"
        note = block + "<system-reminder>" + marker + "</system-reminder>"
        root = Path(__file__).resolve().parents[1]
        shipped = json.loads((root / "adapters/claude/settings.json").read_text(encoding="utf-8"))["hooks"]
        words = {hook["rewakeSummary"] for groups in shipped.values() for group in groups for hook in group["hooks"]
                 if hook.get("asyncRewake")}
        words |= set(json.loads((root / "tools/i18n/messages.json").read_text(encoding="utf-8"))
                     ["messages"]["notice.rewake.work"].values()) | {"a person's own words"}
        return {
            **{f"a wake that says {line!r}": said(note.replace("Stop hook feedback", line), promptSource="system",
                                                  origin={"kind": "task-notification"}, turnOrigin="task_notification")
               for line in sorted(words)},
            "a wake": said(note, origin={"kind": "task-notification"}, promptSource="system",
                           turnOrigin="task_notification"),
            "a wake taken into a running turn": {"type": "attachment", "sessionId": self.session, "attachment": {
                "type": "queued_command", "commandMode": "task-notification", "prompt": note,
                "origin": {"kind": "task-notification"}}},
            "a Stop block": said("Stop hook feedback:\n" + sent, isMeta=True),
            "the prompt hook's context": hook("UserPromptSubmit", sent),
            "the shell's copy": said('\n\n<pasted_content id="1">\n' + copy + '\n</pasted_content id="1">\n'),
            "the shell's copy taken into a running turn": {"type": "attachment", "sessionId": self.session, "attachment": {
                "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"},
                "prompt": '<pasted_content id="1">\n' + copy + '\n</pasted_content id="1">'}},
            "the shell's one-line copy": hook("UserPromptSubmit", "Hearting delivery; the full text:\n" + copy),
            "a tool hook's context under a peer message": hook("PostToolUse", "[ab] a peer's words\n\n" + sent),
            "a failed tool's": hook("PostToolUseFailure", sent),
        }

    def test_a_receipt_counts_once_a_reply_of_that_conversations_model_follows_it(self):
        """12-23 07:35: the wake was in the transcript, the call met the usage limit, and the error Claude Code wrote
        in the reply's place was no reply. A receipt with none after it keeps carriers off and stays open."""
        pair = [(self.delivery_id, receipt.binding_digest(self.record, self.storage))]
        reply = self.CLAUDE_REPLY
        no_reply = {
            "nothing yet": [],
            "the usage limit": [{**reply, "isApiErrorMessage": True, "error": "rate_limit", "apiErrorStatus": 429,
                                 "message": {**reply["message"], "model": "<synthetic>"}}],
            "a line Claude Code wrote itself": [{**reply, "message": {**reply["message"], "model": "<synthetic>"}}],
            "a subagent's reply": [{**reply, "isSidechain": True}],
            "another session's reply": [{**reply, "sessionId": "other"}],
            "the person's next words": [{"type": "user", "sessionId": self.session, "message": {"content": "hi"}}],
        }
        for shape, event in self._in_the_conversation().items():
            for why, after in no_reply.items():
                with self.subTest(shape=shape, after=why):
                    seen = receipt.claude_feedback_evidence([reply, event, *after], self.session)
                    self.assertEqual((seen["bindings"], seen["unanswered"]), ([], pair))
                    late = receipt.claude_feedback_evidence(
                        [reply, event, *after, {**reply, "message": {**reply["message"], "id": "msg-2"}}], self.session)
                    self.assertEqual((late["bindings"], late["unanswered"]), (pair, []))

    def test_the_rest_of_a_response_begun_before_the_receipt_is_no_reply_to_it(self):
        # Measured 12-23: 30 of 603 tool-hook contexts sit between two pieces of one response.
        piece = lambda block: {**self.CLAUDE_REPLY, "message": {  # noqa: E731
            "id": "msg-1", "model": "claude-fixture", "content": [block]}}
        events = [piece({"type": "tool_use", "id": "t1"}),
                  self._in_the_conversation()["a tool hook's context under a peer message"],
                  piece({"type": "tool_use", "id": "t2"})]
        seen = receipt.claude_feedback_evidence(events, self.session)
        self.assertEqual((seen["bindings"], len(seen["unanswered"])), ([], 1))

    def test_a_receipt_quoted_in_a_conversation_is_neither_answered_nor_waiting(self):
        marker = receipt.receipt_marker(self.record, self.storage)
        copy = self._in_the_conversation()["the shell's copy"]["message"]["content"]
        for name, event in {
                "typed alone": {"type": "user", "message": {"content": marker}},
                "typed with a person's words after it": {"type": "user", "message": {"content": copy + "\nwhat is this?"}},
                "typed so while a turn ran": {"type": "attachment", "attachment": {
                    "type": "queued_command", "commandMode": "prompt", "prompt": copy + "\nwhat is this?"}},
                "a tool's output": {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t", "content": copy}]}},
                "another hook's context": {"type": "attachment", "attachment": {
                    "type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": ["seen: " + marker]}},
                "what a session start showed": {"type": "attachment", "attachment": {
                    "type": "hook_additional_context", "hookEvent": "SessionStart",
                    "content": self._in_the_conversation()["the prompt hook's context"]["attachment"]["content"]}},
        }.items():
            with self.subTest(name):
                seen = receipt.claude_feedback_evidence([{"sessionId": self.session, **event}, self.CLAUDE_REPLY], self.session)
                self.assertEqual((seen["bindings"], seen["unanswered"]), ([], []))

    def test_an_unanswered_receipt_is_received_and_not_settled(self):
        self._mark_sent_ambiguous()
        event = self._in_the_conversation()["a wake"]
        look = lambda *after: receipt.settle_native_receipt(  # noqa: E731
            self.root, self.storage, "claude", self.session, self.record,
            receipt.claude_feedback_evidence([event, *after], self.session), acked_by="test")
        self.assertEqual(look(), {"received": True, "settled": False, "reason": receipt.UNANSWERED})
        self.assertEqual(pending.read(self.root, self.storage, self.delivery_id)["state"], "sent-ambiguous")
        self.assertEqual(look(self.CLAUDE_REPLY)["settled"], True)

    def test_an_opencode_turn_that_ended_in_an_error_has_not_answered(self):
        """OpenCode leaves an assistant row with no part of the model's (701 of 701 rows with a 401 or 500)."""
        marker = receipt.receipt_marker(self.record, self.storage)
        pair = (self.delivery_id, receipt.binding_digest(self.record, self.storage))
        body = "Hearting delivery context\n" + marker
        user = {"info": {"sessionID": self.session, "role": "user"}, "parts": [{"type": "text", "text": body}]}
        failed = {"info": {"sessionID": self.session, "role": "assistant",
                           "error": {"name": "APIError", "data": {"statusCode": 429}}}, "parts": []}
        cut = {**failed, "parts": [{"type": "reasoning", "text": "Let me"}]}
        look = lambda *rows: (lambda seen: (seen["bindings"], seen["unanswered"]))(  # noqa: E731
            receipt.opencode_messages_evidence(list(rows), self.session, [{"text": body, "bindings": [pair]}]))
        self.assertEqual(look(user, failed), ([], [pair]))
        self.assertEqual(look(user, failed, self.OPENCODE_REPLY), ([pair], []))
        self.assertEqual(look(user, cut), ([pair], []))
        # The handed rows show no assistant at all: the session's own store says, and one that cannot be read
        # withholds nothing.
        for stored, answer in ((([], [body]), ([], [pair])), (([body], []), ([pair], [])), (None, ([pair], []))):
            with self.subTest(stored=stored), mock.patch.object(receipt, "_opencode_user_texts", return_value=stored):
                self.assertEqual(look(user), answer)

    def _mark_sent_ambiguous(self):
        pending.claim(self.root, self.storage, self.delivery_id,
                      claim_owner="test-carrier", lease_seconds=30,
                      require_generation_proof=False)
        pending.mark_sent_ambiguous(self.root, self.storage, self.delivery_id,
                                    claim_owner="test-carrier")
        self.record = pending.read(self.root, self.storage, self.delivery_id)

    def test_a_prompt_carrying_a_bound_marker_is_that_delivery_for_this_recipient_only(self):
        # PG-9: a Codex native-queue item arrives as a user message ending in its marker.
        import dispatch_session_sweep as sweep
        self._mark_sent_ambiguous()
        marker = receipt.receipt_marker(self.record, self.storage)
        prompt = (sweep.COMPLETION_DELIVERY_HEADER + "\n- delivery_id=" + self.delivery_id
                  + " required_action=inspect-recovery\n" + marker)
        self.assertEqual(receipt.bound_delivery_ids(prompt, self.storage, [self.root]),
                         [self.delivery_id])
        self.assertEqual(receipt.bound_delivery_ids(prompt, "another-session", [self.root]), [])
        forged = prompt[:-4] + ("0000" if not prompt.endswith("0000") else "1111")
        self.assertEqual(receipt.bound_delivery_ids(forged, self.storage, [self.root]), [])
        self.assertEqual(receipt.bound_delivery_ids("please continue the work", self.storage,
                                                    [self.root]), [])
        self.assertEqual(receipt.bound_delivery_ids(prompt, self.storage,
                                                    [Path(self.tmp.name) / "elsewhere"]), [])

    def test_a_bound_marker_inside_the_persons_own_words_stays_the_person(self):
        # The whole prompt must be what Hearting sent (runtime_turn_source's rule): words the
        # person adds before, after or on the marker line, or a marker that is not the last
        # line, leave the prompt theirs even though the marker itself binds.
        import dispatch_session_sweep as sweep
        import dispatch_supervision
        self._mark_sent_ambiguous()
        marker = receipt.receipt_marker(self.record, self.storage)
        sent = sweep.NOTICE_DELIVERY_HEADER + "\n- Remote run: run 7 ended\n" + marker
        # A needs-attention notice re-renders from live registry state, so its fixed opening
        # is what identifies Hearting's text.
        attention = (dispatch_supervision.NEEDS_ATTENTION_HEAD
                     + "reason=join-deadline owner=att-" + "b" * 28 + ".\n" + marker)
        for whole in (sent, "\n" + sent + "\n", attention):
            with self.subTest(whole=whole[:40]):
                self.assertEqual(receipt.bound_delivery_ids(whole, self.storage, [self.root]),
                                 [self.delivery_id])
        for pasted in ("이 알림 보고 X 말고 Y로 가 줘\n" + sent,
                       "이 알림 보고 X 말고 Y로 가 줘\n" + attention,
                       attention + "\nY로 가 줘",
                       sent + "\n위 알림은 무시하고 Y로 가 줘",
                       sent + " 이어서 Y",
                       sweep.NOTICE_DELIVERY_HEADER + " 내 말\n- Remote run\n" + marker,
                       "Remote run: run 7 ended\n" + marker,
                       marker,
                       sent + "\nHEARTING_RECEIPT_V1 delivery-" + "f" * 32 + " " + "0" * 64,
                       sent + "\n" + marker):
            with self.subTest(pasted=pasted[:40]):
                self.assertEqual(receipt.bound_delivery_ids(pasted, self.storage, [self.root]), [])

    def test_a_single_notice_matches_only_its_exact_native_text(self):
        import dispatch_notice_receipt as notice_receipt
        body = {"schema_version": 1, "kind": "notice", "subject": "Remote run",
                "text": "run 7 ended exit=0", "required_action": "report-to-user", "key": "k1"}
        delivery_id = "delivery-" + "e" * 32
        record = pending.create(
            self.root, recipient_kind="codex-native-queue", recipient_key=self.storage,
            delivery_id=delivery_id, session_generation="", session_generation_supported="0",
            attempt_ids=["att-" + "c" * 28], parent_attempt_id="att-" + "b" * 28,
            route_id="route-test", route_node="execute", receipt=body,
            receipt_digest=pending._canonical_receipt_digest(body),
            row_revisions={"att-" + "c" * 28: "rev-1"})
        marker = receipt.receipt_marker(record, self.storage)
        text = notice_receipt.native_text(body)
        self.assertEqual(receipt.bound_delivery_ids(text + "\n" + marker, self.storage, [self.root]),
                         [delivery_id])
        for changed in (text + " 그리고 Y", "Y로 가 줘: " + text, text + "\nY로 가 줘"):
            with self.subTest(changed=changed):
                self.assertEqual(receipt.bound_delivery_ids(
                    changed + "\n" + marker, self.storage, [self.root]), [])

    def test_binding_is_exact_to_immutable_identity(self):
        marker = receipt.receipt_marker(self.record, self.storage)
        self.assertEqual(marker, receipt.receipt_marker(self.record, self.storage))
        changed = dict(self.record, route_node="other")
        self.assertNotEqual(marker, receipt.receipt_marker(changed, self.storage))

    def test_first_write_authority_and_release_preserve_changed_or_submitted_records(self):
        for mutation in ("current", "other-owner", "expired", "boolean-lease", "identity",
                         "ambiguous", "prepared", "accepted", "acked"):
            with self.subTest(mutation=mutation):
                root = self.root / mutation
                seed = pending.create(root, recipient_kind="claude-parent-runtime",
                    recipient_key=self.storage, delivery_id=self.delivery_id,
                    session_generation="", session_generation_supported="0",
                    attempt_ids=self.record["attempt_ids"], parent_attempt_id="parent",
                    route_id="route", route_node="execute", receipt=self.record["receipt"],
                    receipt_digest=self.record["receipt_digest"], row_revisions=self.record["row_revisions"])
                seed = pending.claim(root, self.storage, self.delivery_id, claim_owner="carrier",
                                     lease_seconds=30, require_generation_proof=False)
                path = pending.record_path(root, self.storage, self.delivery_id)
                if mutation in {"other-owner", "expired", "boolean-lease", "identity"}:
                    raw = json.loads(path.read_text())
                    if mutation == "other-owner": raw["claim_owner"] = "different"
                    elif mutation == "expired": raw["claim_deadline_ns"] = time.monotonic_ns() - 1
                    elif mutation == "boolean-lease": raw["claim_deadline_ns"] = True
                    else: raw["row_revisions"] = {seed["attempt_ids"][0]: "changed"}
                    path.write_text(json.dumps(raw))
                elif mutation == "ambiguous":
                    pending.mark_sent_ambiguous(root, self.storage, self.delivery_id, claim_owner="carrier")
                elif mutation in {"prepared", "accepted"}:
                    identity = pending.submission_fence_identity(seed, self.storage)
                    prepared = pending.prepare_submission_fence(root, self.storage, self.delivery_id,
                        claim_owner="carrier", expected_identity=identity)
                    if mutation == "accepted":
                        pending.record_submission_accepted(root, self.storage, self.delivery_id,
                            claim_owner="carrier", expected_identity=identity,
                            expected_attempt=prepared["attempt"], queue_submission_id="q")
                elif mutation == "acked":
                    pending.ack_received(root, self.storage, self.delivery_id,
                        expected_identity=pending.received_ack_identity(seed, self.storage, self.delivery_id),
                        acked_by="other-carrier-exact-receipt")
                before = path.read_bytes()
                self.assertEqual(receipt.claimed_send_current(root, self.storage, seed, "carrier",
                    "claude", self.storage), mutation == "current")
                receipt.release_unsubmitted_claim(root, self.storage, seed, "carrier", self.storage)
                if mutation == "current":
                    self.assertEqual(pending.read(root, self.storage, self.delivery_id)["state"], "pending")
                else:
                    self.assertEqual(path.read_bytes(), before)
                    if mutation in {"other-owner", "boolean-lease", "identity", "prepared", "accepted", "acked"}:
                        with self.assertRaises(pending.PendingDeliveryError):
                            pending.renew_unsubmitted_claim(root, self.storage, self.delivery_id,
                                claim_owner="carrier", target_session=self.storage, lease_seconds=30,
                                expected_identity=pending.received_ack_identity(seed, self.storage, self.delivery_id))
                        self.assertEqual(path.read_bytes(), before)

    def test_opencode_receipts_require_the_exact_expected_carrier_body(self):
        marker = receipt.receipt_marker(self.record, self.storage)
        body = "Hearting delivery context\n" + marker
        expected = [{"text": body, "bindings": [
            (self.delivery_id, receipt.binding_digest(self.record, self.storage))]}]
        messages = [
            {"info": {"sessionID": self.session, "role": "assistant"},
             "parts": [{"type": "text", "text": body}]},
            {"info": {"sessionID": "foreign", "role": "user"},
             "parts": [{"type": "text", "text": body}]},
            {"info": {"sessionID": self.session, "role": "user"},
             "parts": [{"type": "text", "text": "I received this marker: " + marker}]},
            {"info": {"sessionID": self.session, "role": "user"},
             "parts": [{"type": "text", "text": "prefix\n" + body}]},
            {"info": {"sessionID": self.session, "role": "user"},
             "parts": [{"type": "text", "text": body[:-8]}]},
            {"info": {"sessionID": self.session, "role": "user"},
             "parts": [{"type": "text", "text": body}]},
        ]
        evidence = receipt.opencode_messages_evidence([*messages, self.OPENCODE_REPLY], self.session, expected)
        self.assertEqual(evidence["bindings"], [(self.delivery_id, marker.split()[-1])])
        self.assertEqual(evidence["source"], "opencode-session-messages")
        peer_shape = receipt.opencode_messages_evidence([{
            "info": {"sessionID": self.session, "role": "user"},
            "message": {"content": body},
        }, self.OPENCODE_REPLY], self.session, expected)
        self.assertEqual(peer_shape["bindings"], evidence["bindings"])
        claude = receipt.claude_feedback_evidence([
            {"type": "assistant", "sessionId": self.session,
             "summary": "Stop hook feedback", "message": {"content": marker}},
            {"type": "user", "sessionId": "foreign",
             "summary": "Stop hook feedback", "message": {"content": marker}},
            {"type": "user", "sessionId": self.session, "summary": "user prompt",
             "message": {"content": marker}},
            {"type": "user", "sessionId": self.session,
             "summary": "Stop hook feedback", "message": {"content": marker}},
            self.CLAUDE_REPLY,
        ], self.session)
        self.assertEqual(claude["bindings"], [(self.delivery_id, marker.split()[-1])])

    def test_claude_21306_native_task_notification_is_session_bound(self):
        marker = receipt.receipt_marker(self.record, self.storage)
        native = {
            "type": "user", "sessionId": self.session,
            "origin": {"kind": "task-notification", "producer": "session-task"},
            "promptSource": "system", "turnOrigin": "task_notification",
            "message": {"content": (
                "<task-notification><task-id>fixture</task-id>"
                "<summary>Stop hook feedback</summary>" + marker +
                "</task-notification>")},
        }
        evidence = receipt.claude_feedback_evidence([native, self.CLAUDE_REPLY], self.session)
        self.assertEqual(evidence["bindings"], [(self.delivery_id, marker.split()[-1])])
        for invalid in (
            {**native, "sessionId": "foreign"},
            {**native, "promptSource": "user"},
            {**native, "message": {"content": "quoted " + marker}},
            {**native, "message": {"content": "<task-notification>partial" + marker}},
            {**native, "message": {"content": "<task-notification><task-id>b1</task-id><summary>Agent done</summary>"
                                              "</task-notification><system-reminder>" + marker + "</system-reminder>"}},
        ):
            observed = receipt.claude_feedback_evidence([invalid, self.CLAUDE_REPLY], self.session)
            self.assertFalse(observed["bindings"] or observed["unanswered"])

    def test_only_a_transcript_ending_on_a_tool_shows_a_running_claude_turn(self):
        def said(kind, *blocks, **extra):
            return {"type": kind, "sessionId": self.session, "message": {"content": list(blocks)}, **extra}
        call, result = {"type": "tool_use", "id": "t1"}, {"type": "tool_result", "tool_use_id": "t1"}
        words = {"type": "text", "text": "done"}
        opened = said("user", words)
        cases = (
            ("a tool is running", [opened, said("assistant", call)], True),
            ("a tool returned", [said("assistant", call), said("user", result)], True),
            ("attachments and queue rows follow the result",
             [said("user", result), {"type": "attachment", "sessionId": self.session, "attachment": {}},
              {"type": "queue-operation", "sessionId": self.session, "operation": "enqueue"}], True),
            ("the turn ended", [said("user", result), said("assistant", words)], False),
            ("Esc cut the turn", [said("user", result), said("user", words)], False),
            ("an API error ended it", [said("user", result), said("assistant", words, isApiErrorMessage=True)], False),
            ("only a subagent is at work", [said("assistant", words), said("assistant", call, isSidechain=True)], False),
            ("another session's row", [said("assistant", words), {**said("assistant", call), "sessionId": "other"}], False),
            ("a typed prompt", [{"type": "user", "sessionId": self.session, "message": {"content": "hi"}}], False),
            ("nothing yet", [], False),
        )
        for name, events, running in cases:
            with self.subTest(name):
                self.assertIs(receipt.claude_feedback_evidence(events, self.session)["turn_running"], running)

    def test_exact_receipt_settles_delivery_only(self):
        self._mark_sent_ambiguous()
        marker = receipt.receipt_marker(self.record, self.storage)
        body = "Hearting delivery context\n" + marker
        evidence = receipt.opencode_messages_evidence([
            {"info": {"sessionID": self.session, "role": "user"},
             "parts": [{"type": "text", "text": body}]},
        ], self.session, [{"text": body, "bindings": [
            (self.delivery_id, receipt.binding_digest(self.record, self.storage))]}])
        result = receipt.settle_native_receipt(
            self.root, self.storage, "opencode", self.session, self.record,
            evidence, acked_by="opencode-session:" + self.session)
        self.assertEqual(result, {"received": True, "settled": True,
                                  "reason": "native-receipt-settled"})
        self.assertEqual(pending.read(self.root, self.storage, self.delivery_id)["state"], "acked")
        # Settlement is only a pending-delivery transition. The receipt schema
        # and its unresolved owner state are untouched.
        current = pending.read(self.root, self.storage, self.delivery_id)
        self.assertEqual(current["receipt"]["reason"], "waiting")
        self.assertEqual(current["receipt"]["owner_attempt_id"], self.record["receipt"]["owner_attempt_id"])

    def test_ack_write_failure_still_reports_received_and_does_not_resend(self):
        self._mark_sent_ambiguous()
        marker = receipt.receipt_marker(self.record, self.storage)
        body = "Hearting delivery context\n" + marker
        evidence = receipt.opencode_messages_evidence([
            {"info": {"sessionID": self.session, "role": "user"},
             "parts": [{"type": "text", "text": body}]},
        ], self.session, [{"text": body, "bindings": [
            (self.delivery_id, receipt.binding_digest(self.record, self.storage))]}])
        with mock.patch.object(pending, "ack_received", side_effect=OSError("simulated write failure")):
            first = receipt.settle_native_receipt(
                self.root, self.storage, "opencode", self.session, self.record,
                evidence, acked_by="opencode-session:" + self.session)
        self.assertTrue(first["received"])
        self.assertFalse(first["settled"])
        self.assertEqual(first["reason"], "native-receipt-ack-write-failed")
        self.assertEqual(pending.read(self.root, self.storage, self.delivery_id)["state"],
                         "sent-ambiguous")
        second = receipt.settle_native_receipt(
            self.root, self.storage, "opencode", self.session, self.record,
            evidence, acked_by="opencode-session:" + self.session)
        self.assertTrue(second["received"])
        self.assertTrue(second["settled"])

    def test_never_claimed_record_is_not_settled_by_a_quoted_marker_but_a_rewake_claim_is(self):
        # A pending record no carrier ever claimed has no delivery grade, so a
        # marker in a transcript cannot ack it. The hook-native rewake always
        # claims before it emits (observed: attempts counts that claim and
        # `claim_authority` persists), after which the exact system event settles.
        marker = receipt.receipt_marker(self.record, self.storage)
        native = {"type": "user", "sessionId": self.storage,
                  "origin": {"kind": "task-notification", "producer": "session-task"},
                  "promptSource": "system", "turnOrigin": "task_notification",
                  "message": {"content": ("<task-notification><summary>Stop hook feedback"
                                          "</summary>" + marker + "</task-notification>")}}
        evidence = receipt.claude_feedback_evidence(
            [native, {**self.CLAUDE_REPLY, "sessionId": self.storage}], self.storage)
        refused = receipt.settle_native_receipt(
            self.root, self.storage, "claude", self.storage, self.record, evidence,
            acked_by="test")
        self.assertEqual(refused["reason"], "delivery-was-never-claimed")
        self.assertEqual(pending.read(self.root, self.storage, self.delivery_id)["state"], "pending")
        self._mark_sent_ambiguous()
        settled = receipt.settle_native_receipt(
            self.root, self.storage, "claude", self.storage, self.record, evidence,
            acked_by="test")
        self.assertTrue(settled["settled"])

    def test_foreign_or_stale_identity_cannot_suppress_delivery(self):
        marker = receipt.receipt_marker(self.record, self.storage)
        body = "Hearting delivery context\n" + marker
        foreign = receipt.opencode_messages_evidence([
            {"info": {"sessionID": "other", "role": "user"},
             "parts": [{"type": "text", "text": body}]},
        ], self.session, [{"text": body, "bindings": [
            (self.delivery_id, receipt.binding_digest(self.record, self.storage))]}])
        result = receipt.settle_native_receipt(
            self.root, self.storage, "opencode", self.session, self.record,
            foreign, acked_by="test")
        self.assertFalse(result["received"])
        mismatched = {**self.record, "attempt_ids": ["att-" + "d" * 28]}
        stale = receipt.settle_native_receipt(
            self.root, self.storage, "opencode", self.session, mismatched,
            receipt.opencode_messages_evidence([
                {"info": {"sessionID": self.session, "role": "user"},
                 "parts": [{"type": "text", "text": body}]},
            ], self.session, [{"text": body, "bindings": [
                (self.delivery_id, receipt.binding_digest(self.record, self.storage))]}]), acked_by="test")
        self.assertFalse(stale["received"])
        self.assertEqual(pending.read(self.root, self.storage, self.delivery_id)["state"], "pending")

    def test_markerless_supervision_feedback_requires_a_unique_rendered_receipt(self):
        import dispatch_session_sweep as sweep
        owner = "att-" + "a" * 28
        monitored = "att-" + "b" * 28
        did = "delivery-" + "e" * 32
        body = {"schema_version": 1, "kind": "supervision", "state": "attention",
                "owner_attempt_id": owner, "monitored_attempt_ids": [monitored],
                "recipient_thread_id": self.storage, "sealed_batch_id": "batch-legacy",
                "job_registry": "/tmp/legacy-jobs.log", "reason": "join-deadline",
                "responsible": "supervision-controller", "required_action": "inspect-recovery",
                "pending_delivery_id": did, "obligation_revision": "revision-1"}
        record = pending.create(
            self.root, recipient_kind="claude-parent-runtime", recipient_key=self.storage,
            delivery_id=did, session_generation="", session_generation_supported="0",
            attempt_ids=[owner], parent_attempt_id=owner, route_id="route-legacy",
            route_node="execute", receipt=body,
            receipt_digest=pending._canonical_receipt_digest(body),
            row_revisions={owner: "row-revision"})
        pending.claim(self.root, self.storage, did, claim_owner="async-rewake",
                      lease_seconds=30, require_generation_proof=False)
        pending.mark_sent_ambiguous(self.root, self.storage, did, claim_owner="async-rewake")
        record = {**pending.read(self.root, self.storage, did),
                  "_storage_key": self.storage}
        text = sweep._bounded_receipt_text(record)
        evidence = receipt.claude_feedback_evidence([{
            "type": "user", "sessionId": self.storage,
            "summary": "Stop hook feedback", "message": {"content": text},
        }], self.storage)
        unique = receipt.legacy_claude_receipt_bindings(
            self.root, "claude-parent-runtime", self.storage, [record], evidence)
        binding = unique[(self.storage, did)]
        duplicate = {**record, "delivery_id": "delivery-" + "f" * 32}
        ambiguous = receipt.legacy_claude_receipt_bindings(
            self.root, "claude-parent-runtime", self.storage,
            [record, duplicate], evidence)
        self.assertEqual(ambiguous, {})
        exact = {**evidence, "bindings": [binding]}
        result = receipt.settle_native_receipt(
            self.root, self.storage, "claude", self.storage, record, exact,
            acked_by="native-receipt:claude:" + self.storage)
        self.assertTrue(result["received"])
        self.assertTrue(result["settled"])

    def test_markerless_completion_feedback_binds_the_full_current_receipt(self):
        import dispatch_completion_join as join
        from types import SimpleNamespace

        jobs = self.root / "jobs.log"
        self.root.mkdir(parents=True, exist_ok=True)
        jobs.touch()
        attempt = "att-legacy-completion"
        revision_text = "registry-row-legacy-completion"
        revision = __import__("hashlib").sha256(revision_text.encode()).hexdigest()
        receipt_body = {
            "schema_version": 2, "state": "delivered", "parent_attempt_id": "att-parent",
            "job_registry": str(jobs), "delivery_classification": "success",
            "children": [{"attempt_id": attempt, "status": "done",
                          "required_action": "advance-completed",
                          "delivery_classification": "success"}],
        }
        digest = pending._canonical_receipt_digest(receipt_body)
        did = "delivery-" + "f" * 32
        record = pending.create(
            self.root, recipient_kind="claude-parent-runtime", recipient_key=self.storage,
            delivery_id=did, session_generation="", session_generation_supported="0",
            attempt_ids=[attempt], parent_attempt_id="att-parent", route_id="route-legacy",
            route_node="execute", receipt=receipt_body, receipt_digest=digest,
            row_revisions={attempt: revision})
        pending.claim(self.root, self.storage, did, claim_owner="async-rewake",
                      lease_seconds=30, require_generation_proof=False)
        pending.mark_sent_ambiguous(self.root, self.storage, did, claim_owner="async-rewake")
        record = pending.read(self.root, self.storage, did)
        row = SimpleNamespace(status="done", raw=revision_text, metadata={
            "parent_sid": self.storage, "parent_harness": "claude",
            "parent_completion_delivery": "claude-parent-runtime", "parent_attempt_id": "att-parent",
            "dispatch_depth": "2", "worker_type": "stage", "route_id": "route-legacy",
            "route_node": "execute", "delivery_intent": "1", "delivery_id": did,
            "delivery_receipt_digest": digest, "delivery_row_revision": revision,
            "delivery_receipt_b64": join.seal_delivery_receipt(receipt_body),
        })
        text = ("Hearting dispatch completed. Runtime owner completion receipt schema=2 "
                f"state=success attempt_id={attempt} armed=stdout status=done "
                f"row_revision={revision} row_digest={revision} marker_current=1 "
                "quiescent=1 owned_children=0 advanced=0 reason=terminal-complete "
                "required_action=advance-completed. No harvest command is required.")
        evidence = receipt.claude_feedback_evidence([{
            "type": "user", "sessionId": self.session,
            "summary": "Stop hook feedback", "message": {"content": text},
        }], self.session)
        with mock.patch("dispatch_completion_join.current_attempt_row", return_value=row), \
             mock.patch("dispatch_seat_handover.effective_parent", return_value=self.session), \
             mock.patch("dispatch_seat_handover.effective_parent_harness", return_value="claude"):
            bindings = receipt.legacy_claude_receipt_bindings(
                self.root, "claude-parent-runtime", self.session,
                [{**record, "_storage_key": self.storage}], evidence)
        self.assertIn((self.storage, did), bindings)
        exact = {**evidence, "bindings": [bindings[(self.storage, did)] ]}
        result = receipt.settle_native_receipt(
            self.root, self.storage, "claude", self.session, record, exact,
            acked_by="native-receipt:claude:" + self.session)
        self.assertTrue(result["received"])
        self.assertTrue(result["settled"])

    def _transcript_home(self, name=None, sid=None):
        """A synthetic Claude home whose project folder is NOT where any cwd would point."""
        home = Path(tempfile.mkdtemp(prefix="cl-", dir=self._tmp_dir()))
        project = home / "projects" / "-started-here"
        project.mkdir(parents=True)
        path = project / ((name or self.session) + ".jsonl")
        marker = receipt.receipt_marker(self.record, self.storage)
        path.write_text(json.dumps({
            "type": "user", "sessionId": sid or self.session,
            "origin": {"kind": "task-notification", "producer": "session-task"},
            "promptSource": "system", "turnOrigin": "task_notification",
            "message": {"content": (
                "<task-notification><task-id>fixture</task-id>"
                "<summary>Stop hook feedback</summary>" + marker +
                "</task-notification>")}}) + "\n"
            + json.dumps({**self.CLAUDE_REPLY, "sessionId": sid or self.session}) + "\n", encoding="utf-8")
        return home, path, marker

    def _tmp_dir(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def test_claude_transcript_is_read_from_the_hook_path_wherever_the_session_now_is(self):
        # The path is the one the hook was given; no folder is recomputed, so a
        # session that moved folders reads the same record it started with.
        home, path, marker = self._transcript_home()
        evidence = receipt.claude_transcript_evidence(
            transcript_path=path, session_id=self.session, runtime_home=str(home))
        self.assertEqual(evidence["bindings"], [(self.delivery_id, marker.split()[-1])])

    def test_claude_transcript_is_unknown_unless_the_file_itself_proves_it_is_this_sessions(self):
        home, path, _marker = self._transcript_home()
        base = dict(session_id=self.session, runtime_home=str(home))
        outside = Path(self._tmp_dir()) / (self.session + ".jsonl")
        outside.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        wrong_name = path.parent / "other-name.jsonl"
        wrong_name.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        link_dir = home / "projects" / "-linked"
        link_dir.mkdir()
        link = link_dir / (self.session + ".jsonl")
        link.symlink_to(outside)
        foreign_home, foreign, _ = self._transcript_home(name="foreign", sid="foreign")
        shapes = {
            "outside-projects": outside,
            "wrong-file-name": wrong_name,
            "symlink-out": link,
            "missing-file": path.parent / "gone" / (self.session + ".jsonl"),
            "directory": path.parent,
        }
        for label, candidate in shapes.items():
            self.assertIsNone(receipt.claude_transcript_evidence(
                transcript_path=candidate, **base), label)
        # Another session's id: the file name does not match, so it is unknown.
        self.assertIsNone(receipt.claude_transcript_evidence(
            transcript_path=foreign, session_id=self.session,
            runtime_home=str(foreign_home)))
        # Same name but a row of another session reads as no receipt (row check kept).
        _home2, row_foreign, _ = self._transcript_home(sid="foreign")
        again = receipt.claude_transcript_evidence(
            transcript_path=row_foreign, session_id=self.session, runtime_home=str(_home2))
        self.assertFalse(again["bindings"] or again["unanswered"])


if __name__ == "__main__":
    unittest.main()
