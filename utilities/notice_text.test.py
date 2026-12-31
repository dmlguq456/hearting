#!/usr/bin/env python3
"""Notice headings and instructions follow the declared language; receipt lines do not."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import ast
import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import codex_queue_delivery  # noqa: E402
import context_alert  # noqa: E402
import delivery_first_line  # noqa: E402
import dispatch_completion_join as join  # noqa: E402
import dispatch_recipient_receipt as recipient_receipt  # noqa: E402
import dispatch_session_sweep as sweep  # noqa: E402
import dispatch_supervision  # noqa: E402
import notice_text  # noqa: E402
import peer_servers  # noqa: E402
import session_notice  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


peer = _load("notice_peer_message", HERE / "peer-message.py")


def language(name):
    return mock.patch.dict(os.environ, {"FLEET_NOW_LANG": name})


def markers(text):
    return [line for line in text.splitlines() if line.startswith("HEARTING_RECEIPT_V1 ")]


class Catalog(unittest.TestCase):
    @staticmethod
    def rewake_lines():
        """The words the shipped Claude settings carry for a hook that wakes a window."""
        hooks = json.loads((ROOT / "adapters/claude/settings.json").read_text(encoding="utf-8"))["hooks"]
        keys = {"dispatch-owner-rewake.py": "notice.rewake.work", "peer-steward-rewake.py": "notice.rewake.watch"}
        return {keys[hook["command"].rsplit(" ", 1)[-1]]: hook["rewakeSummary"]
                for groups in hooks.values() for group in groups for hook in group["hooks"] if hook.get("asyncRewake")}

    def test_every_english_entry_is_the_literal_the_code_falls_back_to(self):
        messages = json.loads((ROOT / "tools/i18n/messages.json").read_text(encoding="utf-8"))["messages"]
        literals = {
            "notice.header.notice": sweep.NOTICE_DELIVERY_HEADER,
            "notice.header.gate": sweep.GATE_DELIVERY_HEADER,
            "notice.header.completion": sweep.COMPLETION_DELIVERY_HEADER,
            "notice.header.overflow": sweep.OVERFLOW_HEADER,
            "notice.header.supervision_attention": dispatch_supervision.NEEDS_ATTENTION_HEAD,
            "notice.header.stop": (carrier := _load("notice_carrier", HERE / "codex_turn_carrier.py")).STOP_HEADER,
            **{"notice.open_work." + kind: words for kind, words in carrier._OPEN_WORK.items()},
            **self.rewake_lines(),
            "notice.followup.finished_summary": join.RUNTIME_V1_FOLLOWUP_PREFIXES[True],
            "notice.followup.finished": join.RUNTIME_V1_FOLLOWUP_PREFIXES[False],
            "notice.peer.secret_answer": peer._SECRET_ANSWER_NOTE,
            **{"notice.first." + name: english for name, english in delivery_first_line.WORDS.items()},
            **{"notice.servers." + reason.replace("-", "_"): english for reason, english in peer_servers._WORDS.items()},
        }
        sources = [HERE / name for name in ("dispatch_session_sweep.py", "delivery_first_line.py", "notice_text.py", "dispatch_supervision.py", "dispatch_recipient_receipt.py",
                                         "peer-message.py", "peer-steward.py", "peer_servers.py", "peer_request_cmd.py",
                                         "workflow-supervisor.py")]
        sources.append(ROOT / "hooks/dispatch-owner-rewake.py")
        for path in sources:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call) or len(node.args) < 2:
                    continue
                key, english = node.args[0], node.args[1]
                if (isinstance(key, ast.Constant) and str(key.value).startswith("notice.")
                        and isinstance(english, ast.Constant)):
                    self.assertEqual(literals.setdefault(key.value, english.value), english.value, key.value)
        self.assertEqual({key for key in messages if key.startswith("notice.")}, set(literals))
        literals |= {**dict(context_alert.LINES.values()), "context.compaction_near": context_alert.COMPACTION_NEAR}
        for key, english in literals.items():
            with self.subTest(key=key):
                self.assertEqual(messages[key]["en"], english)
                self.assertRegex(messages[key]["ko"], "[가-힣]")


class MovedWindow(unittest.TestCase):
    def test_an_alert_names_its_job_and_server_and_no_command(self):
        receipt = {"kind": "supervision", "owner_attempt_id": "att-1", "reason": "attempt-stalled"}
        with mock.patch("dispatch_recipient_receipt.receipt_marker", return_value="HEARTING_RECEIPT_V1 d x"):
            for continued, said in ((None, "att-1 needs a look on node-b: attempt-stalled."),
                                    ({"resume_at": "10:00"}, "att-1 stopped on node-b (attempt-stalled) and goes on by itself.")):
                record = {"receipt": receipt, sweep.STORAGE_KEY: "s", dispatch_supervision.CONTINUED_KEY: continued}
                head, line, marker, where = sweep.moved_delivery_text(Path("/x"), record, "node-b", lang="en").split("\n")
                self.assertEqual((head, line, marker), (sweep.NOTICE_DELIVERY_HEADER, "- " + said, "HEARTING_RECEIPT_V1 d x"))
                self.assertTrue(where.startswith("This work is on node-b, which this window has left"))


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "dispatch"
        self.root.mkdir()
        (self.root / "jobs.log").touch()

    def notice(self, key, text, harness="claude", action="read-notice"):
        with mock.patch("peer_obligations.ensure_normal_runner", return_value=False), \
             mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False):
            row = session_notice.notify(harness, "ses-1", key=key, subject="compute run", text=text,
                                        required_action=action, jobs=self.root / "jobs.log")
        return {**row, sweep.STORAGE_KEY: "ses-1"}

    def render(self, records, name):
        with language(name):
            return sweep.delivery_context([(self.root, records)])

    def test_headings_follow_the_language_and_receipt_lines_keep_their_bytes(self):
        records = [self.notice("compute-run:a", "run a failed", action="report-to-user")]
        completion = {"delivery_id": "delivery-" + "a" * 32, "receipt": {"state": "ready", "children": []},
                      sweep.STORAGE_KEY: "ses-1"}
        with mock.patch.object(sweep, "_bounded_receipt_text",
                               return_value="attempt_id=att-1 required_action=advance-completed"):
            english = self.render(records + [completion], "en")
            korean = self.render(records + [completion], "ko")
        for header in (sweep.NOTICE_DELIVERY_HEADER, sweep.COMPLETION_DELIVERY_HEADER):
            self.assertIn(header, english)
            self.assertNotIn(header, korean)
        self.assertIn("Hearting 알림.", korean)
        self.assertIn("Hearting 런타임 전달.", korean)
        self.assertNotRegex(english, "[가-힣]")
        for text in (english, korean):
            self.assertIn("attempt_id=att-1 required_action=advance-completed", text)
            self.assertIn("compute run: run a failed (required_action=report-to-user)", text)
        self.assertEqual(markers(english), markers(korean))
        self.assertTrue(markers(korean))

    def test_routine_and_attention_lines_follow_the_language(self):
        records = [self.notice(f"compute-run:gpu-a-20261222-12000{i}-x",
                               f"run gpu-a-20261222-12000{i}-x on gpu-a ended with exit {code}; "
                               f"read it with: compute-hosts tail gpu-a-20261222-12000{i}-x",
                               action="report-to-user")
                   for i, code in ((1, 0), (2, 0), (3, 2))]
        english = self.render(records, "en")
        korean = self.render(records, "ko")
        self.assertIn("Needs attention (1), shown first:", english)
        self.assertIn("Routine, nothing to do (2 runs): 2 ended normally -- ", english)
        self.assertIn("확인 필요(1건), 먼저 표시:", korean)
        self.assertIn("평소 알림, 할 일 없음(run 2건): 정상 종료 2건 -- gpu-a-", korean)
        self.assertEqual(markers(english), markers(korean))

    def test_a_delivery_is_recognized_in_either_language(self):
        records = [self.notice("compute-run:b", "finished", harness="opencode")]
        for sent, reader in (("ko", "en"), ("en", "ko")):
            body = self.render(records, sent)
            messages = [{"info": {"sessionID": "ses-1", "role": "user"},
                         "parts": [{"type": "text", "text": body}]}]
            with language(reader), self.subTest(sent=sent, reader=reader):
                expected = sweep._opencode_delivery_expectations([self.root], "opencode-turn", "ses-1", messages)
                self.assertEqual([item["text"] for item in expected], [body])
                self.assertEqual(recipient_receipt.bound_delivery_ids(body, "ses-1", [self.root]),
                                 [records[0]["delivery_id"]])
        for name in ("ko", "en"):
            with language(name):
                body = codex_queue_delivery.native_batch_unit_body(self.root, "ses-1", records)
            self.assertEqual(body.startswith("Hearting 알림 — "), name == "ko")
            self.assertEqual(notice_text.under_first_line(body).startswith("Hearting 알림."), name == "ko")

    def test_a_finished_owner_line_is_matched_across_languages(self):
        with language("ko"):
            korean = join.runtime_v1_followup_prefix(True)
        english = join.RUNTIME_V1_FOLLOWUP_PREFIXES[True]
        self.assertTrue(korean.startswith("owner가 끝났습니다."))
        self.assertEqual(set(join.runtime_v1_followup_forms(True)), {korean, english})


class PeerGuidance(unittest.TestCase):
    def test_ordinary_request_guidance(self):
        with language("en"):
            self.assertTrue(peer._ordinary_receiver_guidance().startswith(
                "A message from another session. If it asks for work, do that work and reply once with the result;"))
        with language("ko"):
            korean = peer.receiver_guidance("hello", {"harness": "claude", "session_id": "ses-1"})
        self.assertTrue(korean.startswith("다른 세션이 보낸 글입니다. 일을 부탁하는 글이면 그 일을 하고 결과를 한 번 답하세요"), korean)

    def test_request_commands_are_the_same_bytes(self):
        import peer_request
        transfer = {"request": {"id": "rq-0a1b2c", "role": "request", "revision": 2}}
        texts = {}
        for name in ("en", "ko"):
            with language(name), \
                 mock.patch.object(peer, "_reference_transfer_from_text", return_value=("f" * 32, transfer)), \
                 mock.patch.object(peer, "_reference_target_matches", return_value=True), \
                 mock.patch.object(peer_request, "valid_seal", return_value=True), \
                 mock.patch.object(peer, "_discussion_turn_guidance", return_value=""):
                texts[name] = peer._request_receiver_guidance("x", {})
        self.assertTrue(texts["en"].startswith("Peer request rq-0a1b2c (revision 2) from another session."))
        self.assertTrue(texts["ko"].startswith("다른 세션의 Peer request rq-0a1b2c(revision 2)"))
        self.assertEqual(re.findall("`([^`]+)`", texts["en"]), re.findall("`([^`]+)`", texts["ko"]))

    def test_the_persons_words_line_follows_the_language(self):
        import peer_request
        transfer = {"request": {"id": "rq-0a1b2c", "role": "notice", "revision": 1}}
        texts = {}
        for name in ("en", "ko"):
            with language(name), \
                 mock.patch.object(peer, "_reference_transfer_from_text", return_value=("f" * 32, transfer)), \
                 mock.patch.object(peer, "_reference_target_matches", return_value=True), \
                 mock.patch.object(peer_request, "valid_seal", return_value=True), \
                 mock.patch.object(peer_request, "is_said", return_value=True):
                texts[name] = peer._request_receiver_guidance("x", {})
        self.assertTrue(texts["en"].startswith("The person's own words, put into peer discussion rq-0a1b2c"))
        self.assertTrue(texts["ko"].startswith("지금 참여 중인 Peer discussion rq-0a1b2c에 넣은 사용자 말씀입니다."))
        self.assertEqual(re.findall("`([^`]+)`", texts["en"]), re.findall("`([^`]+)`", texts["ko"]))


class Unreadable(unittest.TestCase):
    def test_a_missing_catalog_keeps_the_english_form(self):
        with mock.patch.object(notice_text, "_ui", side_effect=OSError("gone")):
            self.assertEqual(notice_text.text("notice.other", "Other notices:", "ko"), "Other notices:")
            self.assertEqual(notice_text.language(), "en")


if __name__ == "__main__":
    unittest.main()
