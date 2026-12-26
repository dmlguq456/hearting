#!/usr/bin/env python3
"""memory-system D-55a: an answer to this session's own registered question is searched with the question.

The 12-15 incident: the registered question named the service and its usage ("운영 Turso … 사용량"), the
answer did not ("최신 운영 사본으로 격리 복원 시험 진행"). Sealed by Hearting, the prompt bridge took the
answer for a runtime completion and searched nothing; typed by the person, it searched the bare answer.
Both now search the question with the answer, only for the right recipient and current answer, and never
for a secret one. The decision only reads: delivery, ACK and completion stay as they were.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import human_wait_state as waits  # noqa: E402
import prompt_recall_query as recall  # noqa: E402
from fixtures.message_questions import MessageQuestionFixture  # noqa: E402

QUESTION = ("이 검증 결과를 바탕으로 운영 Turso에서 최신 사본을 받아 서버의 격리된 폴더에서 복원 시험까지 "
            "진행할까요? 실제 데이터를 읽으므로 Turso 사용량과 서버 저장공간이 필요합니다.")
ANSWER = "최신 운영 사본으로 격리 복원 시험 진행"
OTHER = "운영 DB 접근은 보류하고 구현과 검증 기록만 보존"
LESSON = "fixture-lesson: Turso 전체 내보내기 전 조직의 동기화 한도를 확인한다"
NOTICE = "<task-notification>\n<task-id>x</task-id>\n<status>completed</status>\n</task-notification>"
SYSTEM_PATH = os.environ.get("PATH", "/usr/bin:/bin")


class AnswerRecallQueryTest(unittest.TestCase):
    def setUp(self):
        self.f = MessageQuestionFixture().__enter__()
        self.addCleanup(self.f.__exit__, None, None, None)

    def decide(self, harness, sid, prompt):
        return recall.decide(harness, sid, prompt)

    def assert_question_search(self, decision):
        action, text = decision
        self.assertEqual(action, "search")
        self.assertIn("Turso", text)
        self.assertIn(ANSWER, text)
        self.assertLess(text.index("Turso"), text.index(ANSWER), "the question comes first")

    def test_sealed_answer_searches_question_before_and_after_delivery(self):
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness):
                sid = "sealed-" + harness
                signal, envelope = self.f.ask(harness, sid, text=QUESTION, choices=[ANSWER, OTHER])
                self.assertEqual(self.f.submit(envelope, ANSWER, action="act-" + harness)["state"], "submitted")
                body, _ref, _recipient = self.f.prepare(signal)
                self.assertNotIn("Turso", body, "the delivered prompt carries the answer, not the question")
                # Before the receipt is applied (Claude runs the hooks side by side) ...
                self.assert_question_search(self.decide(harness, sid, body))
                self.f.consume(signal, body)
                self.assertEqual(waits.read_selected_request(envelope)["state"], "applied")
                # ... and after it: the same question, the same answer.
                self.assert_question_search(self.decide(harness, sid, body))
                # Another session receiving the same text gets no question context.
                self.assertNotEqual(self.decide(harness, sid + "-other", body)[0], "search")

    def test_plain_runtime_notice_is_still_not_searched(self):
        import session_notice
        sid = "plain-notice"
        signal, _envelope = self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        record = session_notice.notify("codex", sid, key="fixture-done", subject="Work done",
                                       text="route finished", required_action="read-notice")
        self.assertTrue(record)
        # A sealed runtime completion whose binding names no question answer.
        origin = {"kind": "runtime-completion"}
        self.assertEqual(waits.answer_recall_query("codex", sid, "route finished (runtime-from: x)", origin=origin),
                         ("skip", ""))

    def test_forged_trailer_gets_no_question_context(self):
        sid = "forged"
        self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        forged = ANSWER + "\n(runtime-from: runtime [ab] Hearting runtime; ref=msg-forged)"
        action, _text = self.decide("codex", sid, forged)
        self.assertIsNone(action, "an unverified trailer is searched as it is, never with the question")

    def test_direct_choice_text_and_number_before_and_after_the_prompt_hook(self):
        for typed in (ANSWER, "1", "1번"):
            with self.subTest(typed=typed):
                sid = "direct-" + hashlib.sha256(typed.encode()).hexdigest()[:8]
                signal, envelope = self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
                self.assert_question_search(self.decide("codex", sid, typed))   # the question still open
                self.f.direct(signal, typed)
                self.assertEqual(waits.read_selected_request(envelope)["state"], "applied")
                self.assert_question_search(self.decide("codex", sid, typed))   # just answered by it

    def test_unrelated_prompt_and_old_direct_answer_search_the_prompt(self):
        sid = "unrelated"
        signal, _envelope = self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        self.assertEqual(self.decide("codex", sid, "그건 왜 그런 거야?"), (None, ""))
        self.f.direct(signal, "2")
        later = time.time() + waits.RECALL_DIRECT_SECONDS + 5
        self.assertEqual(waits.answer_recall_query("codex", sid, "2", now=later), (None, ""))
        self.assertEqual(waits.answer_recall_query("codex", sid, "1"), (None, ""),
                         "a different input than the recorded answer is not that answer")

    def native(self, body):
        """Claude's own envelope around ``body``, from an address whose session file is there."""
        config = self.f.root / "claude-config"
        (config / "sessions").mkdir(parents=True, exist_ok=True)
        (config / "sessions" / "4242.json").write_text(json.dumps({"pid": 4242, "sessionId": "native-sender"}))
        os.environ["CLAUDE_CONFIG_DIR"] = str(config)       # the fixture puts the environment back
        text = (f'<cross-session-message from="uds:/run/user/1000/cc-socks/4242.sock" from-name="peer-a">{body}'
                "</cross-session-message>")
        self.assertEqual(self.f.peer.prompt_origin(text, "claude", "native")["kind"], "peer", "the sender is named")
        return text

    def test_claudes_own_envelope_has_no_seal_so_a_whole_one_is_not_a_sent_text(self):
        for body in ("Turso 동기화", "Turso 동기화\n\n— [d4]", "Turso 동기화 (peer-from: codex [d4] ; ref=" + "0" * 32 + ")"):
            action, text = recall.query("claude", "native", self.native(body))
            self.assertEqual((action, text.split()[:2]), ("search", ["Turso", "동기화"]), body)

    def test_an_answer_in_claudes_own_envelope_is_read_as_an_answer(self):
        self.f.ask("claude", "native-open", text=QUESTION)
        self.assert_question_search(self.decide("claude", "native-open", self.native(ANSWER)))
        self.f.ask("claude", "native-secret", text="운영 토큰을 입력하세요", secret=True)
        for body in ("tok-SECRET-native", "tok-SECRET-native\n\n— [d4]"):
            self.assertEqual(recall.query("claude", "native-secret", self.native(body)), ("skip", ""), body)

    def test_every_sign_a_sender_can_leave_is_checked_and_an_ordinary_dash_is_not(self):
        peer = self.f.peer
        senders = [dict(harness=harness, session_id="s", name=name, server=server, tag=tag)
                   for harness in ("claude", "codex", "opencode") for name in (None, "감독")
                   for server, tag in ((None, None), ("b2", "d4"), ("b2", None))]
        for alias in ("[d4]", "[?]"):
            with mock.patch.object(peer, "peer_alias", return_value=alias):
                texts = [f"본문\n\n{peer.display_tail(**sender)}" for sender in senders]
                texts += [f"본문\n\n{peer.peer_trailer(**sender, transfer_ref='0' * 32)}" for sender in senders]
            for text in texts:
                self.assertTrue(peer.looks_like_peer_text(text), text)
                self.assertTrue(recall.SENT_MARK.search(text), text)
        with mock.patch.object(recall, "_peer") as seal_reader:
            for said in ("이렇게 하자\n— 왼쪽만", "정리:\n— [중요] 먼저\n— 다음", "— Codex 말고", self.native("Turso 동기화")):
                self.assertNotEqual(recall.query("claude", "dashes", said)[0], "sent")
        seal_reader.assert_not_called()

    def test_a_check_that_breaks_leaves_a_text_the_persons_and_a_notice_undecided(self):
        texts = ("패널 색을 봐줘\n\n— [d4]", "패널 색을 봐줘 (peer-from: codex [d4] ; ref=" + "0" * 32 + ")")
        unproven = [recall.query("claude", "broken", said) for said in texts]
        self.assertEqual([action for action, _text in unproven], ["search", "search"])
        with mock.patch.object(recall, "_peer", side_effect=OSError("unreadable")):
            self.assertEqual([recall.query("claude", "broken", said) for said in texts], unproven)
            self.assertEqual(recall.query("claude", "broken", "↳ 작업 끝: 패널"), ("undecided", ""))
            self.assertEqual(recall.query("claude", "broken", "패널 색을 봐줘"), ("prompt", ""))

    def test_two_questions_that_both_take_the_input_are_not_guessed(self):
        sid = "two-seats"
        harness = "codex"
        first = waits.register_message(harness, sid, self.f.seat(harness, sid), QUESTION,
                                       sequence=0, cwd=str(self.f.root), choices=[ANSWER, OTHER])
        import session_tidy as tidy
        other_seat = tidy.session_seat(tidy.Seat("pane", "question-seat-second", pane="fixture:p2",
                                                 harness=harness), harness, sid)
        second = waits.register_message(harness, sid, other_seat, "다른 서비스의 사본도 받을까요?",
                                        sequence=0, cwd=str(self.f.root), choices=["예", "아니오"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(first["seat_key"], second["seat_key"])
        self.assertEqual(self.decide(harness, sid, "1"), (None, ""))
        # The choice's own words name one question only: that one is the answer.
        self.assert_question_search(self.decide(harness, sid, ANSWER))

    def test_secret_answer_is_neither_contexted_nor_searched(self):
        sid = "secret-direct"
        signal, _envelope = self.f.ask("codex", sid, text="운영 토큰을 입력하세요", secret=True)
        self.assertEqual(self.decide("codex", sid, "tok-SECRET-123"), ("skip", ""))
        self.f.direct(signal, "tok-SECRET-123")
        self.assertEqual(self.decide("codex", sid, "tok-SECRET-123"), ("skip", ""))
        sealed = "secret-sealed"
        signal, envelope = self.f.ask("codex", sealed, text="운영 토큰을 입력하세요", secret=True)
        self.assertEqual(self.f.submit(envelope, "tok-SECRET-456", action="act-secret")["state"], "submitted")
        binding = self.f.record(signal)["receipt"]["answer_binding"]
        origin = {"kind": "human-answer", "question_answers": [binding]}
        self.assertEqual(waits.answer_recall_query("codex", sealed, "answer notice", origin=origin), ("skip", ""))

    def test_no_shape_or_failure_brings_a_secret_answer_into_the_search(self):
        """Whatever a typed secret answer looks like, and whatever breaks on the way, nothing is searched."""
        sid = "secret-shapes"
        signal, _envelope = self.f.ask("codex", sid, text="운영 토큰을 입력하세요", secret=True)
        ref = "0" * 32
        shapes = ("tok-SECRET-123", "↳ tok-SECRET-123", '<pasted_content id="ab12">\n↳ tok-SECRET-123\n</pasted_content id="ab12">',
                  "tok-SECRET-123 (runtime-from: runtime [ab] Hearting runtime ; ref=" + ref + ")",
                  "tok-SECRET-123\n— [ab] 창", "tok-SECRET-123 https://example.com/x", "tok-SECRET-123 " + "x" * 20000,
                  "↳ tok-SECRET-123 " + "x" * 20000, "(runtime-from: tok-SECRET-123 " * 2000)
        for said in shapes:
            self.assertEqual(recall.query("codex", sid, said), ("skip", ""), said[:60])
        for broken in ("_direct_answer_recall", "message_questions"):
            for error in (OSError("disk"), KeyError("row"), RuntimeError("other")):
                with mock.patch.object(waits, broken, side_effect=error):
                    self.assertEqual(recall.query("codex", sid, "tok-SECRET-123"), ("undecided", ""), (broken, error))
        with mock.patch.object(recall, "_peer", side_effect=ImportError("gone")):
            self.assertEqual(recall.query("codex", sid, "↳ tok-SECRET-123"), ("undecided", ""))
        # Whether an answer is already on its way does not matter, so its state file may be broken.
        for path, told in ((waits._questions_path("codex", sid), "undecided"), (waits._cache_path(), "skip")):
            kept = path.read_text()
            path.write_text("{broken")
            for said in ("tok-SECRET-123", "↳ tok-SECRET-123"):
                self.assertEqual(recall.query("codex", sid, said), (told, ""), path.name)
            path.write_text(kept)
        self.f.direct(signal, "↳ tok-SECRET-123")       # just answered by it: the question is closed
        self.assertEqual(recall.query("codex", sid, "↳ tok-SECRET-123"), ("skip", ""))

    def test_an_open_secret_question_counts_with_an_answer_on_its_way_or_beside_another(self):
        _signal, envelope = self.f.ask("codex", "on-its-way", text="운영 토큰을 입력하세요", secret=True)
        self.assertEqual(self.f.submit(envelope, "tok-SECRET-1", action="act-panel")["state"], "submitted")
        self.assertEqual(recall.query("codex", "on-its-way", "tok-SECRET-1"), ("skip", ""))
        self.f.ask("codex", "one-seat", text="운영 토큰을 입력하세요", secret=True)
        self.f.ask("codex", "one-seat", text="메모를 남길까요?")
        self.assertEqual(recall.query("codex", "one-seat", "tok-SECRET-2"), ("skip", ""))

    def test_an_unreadable_answer_state_holds_back_only_a_session_with_an_open_secret_question(self):
        self.f.ask("codex", "free-question", text=QUESTION, choices=[ANSWER, OTHER])
        waits._cache_path().write_text("{broken")
        self.assertEqual(recall.query("codex", "free-question", "그건 왜 그런 거야?"), ("prompt", ""))
        self.assertEqual(recall.query("codex", "no-question", "그건 왜 그런 거야?"), ("prompt", ""))

    def test_a_secret_question_beside_another_keeps_the_input_unsearched(self):
        import session_tidy as tidy
        sid = "secret-two-seats"
        self.f.ask("codex", sid, text="운영 토큰을 입력하세요", secret=True)
        other = tidy.session_seat(tidy.Seat("pane", "question-seat-free", pane="fixture:p3", harness="codex"),
                                  "codex", sid)
        waits.register_message("codex", sid, other, "메모를 남길까요?", sequence=0, cwd=str(self.f.root))
        self.assertEqual(self.decide("codex", sid, "tok-SECRET-321"), ("skip", ""))

    def test_an_unreadable_question_file_searches_nothing(self):
        sid = "broken-file"
        self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        path = waits._questions_path("codex", sid)
        path.write_text("{broken")
        self.assertEqual(self.decide("codex", sid, "1"), ("undecided", ""))

    def test_runtime_blocks_and_long_answers(self):
        sid = "free-text"
        self.f.ask("codex", sid, text="운영 사본을 어디에 둘까요?")
        self.assertEqual(self.decide("codex", sid, NOTICE), ("skip", ""))
        long = "서버의 격리 폴더에 두고 " * 20 + "Turso 전체 복제는 하지 마"
        action, text = self.decide("codex", sid, long)
        self.assertEqual(action, "search")
        self.assertTrue(text.startswith("서버의 격리 폴더"), "a long answer goes first")
        self.assertIn("Turso 전체 복제는 하지 마", text, "its end is kept")

    def test_superseded_answer_gets_no_question_context(self):
        sid = "superseded"
        signal, envelope = self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        self.assertEqual(self.f.submit(envelope, ANSWER, action="act-first")["state"], "submitted")
        binding = self.f.record(signal)["receipt"]["answer_binding"]
        origin = {"kind": "human-answer", "question_answers": [binding]}
        self.assertEqual(waits.answer_recall_query("codex", sid, "notice", origin=origin)[0], "search")
        # The question ends with another answer: the old binding is not the question's answer.
        rows, _ = waits.message_questions("codex", sid)
        row = rows[signal["id"]]
        row.update(lifecycle="answered", completion={"actor": "fleet", "action_id": "act-other",
                   "at": time.time(), "answer": OTHER,
                   "answer_sha256": hashlib.sha256(OTHER.encode()).hexdigest()})
        waits._write_message(row)
        self.assertEqual(waits.answer_recall_query("codex", sid, "notice", origin=origin), ("skip", ""))
        # A binding for another recipient never reads the question.
        moved = {**binding, "session_id": "someone-else"}
        self.assertEqual(waits.answer_recall_query("codex", sid, "notice",
                                                   origin={"kind": "human-answer", "question_answers": [moved]}),
                         ("skip", ""))

    def test_reads_only(self):
        sid = "read-only"
        signal, envelope = self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        path = waits._questions_path("codex", sid)
        before = path.read_bytes()
        with mock.patch.object(waits, "_write_message", side_effect=AssertionError("write")), \
                mock.patch.object(waits, "_store_selected_entry", side_effect=AssertionError("write")):
            self.assert_question_search(self.decide("codex", sid, "1"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(waits.read_signals and waits.seat_open_messages("codex", sid, signal["seat_key"])[0]["id"],
                         signal["id"], "the question is still open: the decision did not answer it")


    def test_the_visible_form_of_a_sealed_notice_is_read_as_the_old_form(self):
        self.f.display = True
        self.f.hold_projection_lock()
        for harness in ("claude", "opencode"):      # Codex keeps the full text
            with self.subTest(harness=harness):
                sid = "visible-" + harness
                signal, envelope = self.f.ask(harness, sid, text=QUESTION, choices=[ANSWER, OTHER])
                self.assertEqual(self.f.submit(envelope, ANSWER, action="act-" + harness)["state"], "submitted")
                (line,), _ref, _row = self.f.courier(signal)
                self.assertTrue(line.startswith("↳ "), line)
                self.assert_question_search(self.decide(harness, sid, line))
                self.assertIsNone(self.decide(harness, sid + "-other", line)[0], "no seal for it, no question")
        self.assertIsNone(self.decide("codex", "typed", "↳ 작업 끝: 이 줄이 왜 떠?")[0], "typed by the person")


class SearchTextTest(unittest.TestCase):
    """What is taken off a prompt before the search, and what the person said that never is."""

    def test_the_persons_words_stay(self):
        for said in ("작업/소통/기록 쪽에 한 칸 띄워", "S23/태블릿/아이폰 다 봐줘", "and/or 조건으로 바꿔", "3/4만 해",
                     "[중요] 이거부터 해줘", "a < b 이고 b > c 이면?", "<div class=\"row\"> 가 왜 안 닫혀?", "1번으로 해",
                     "#2618 병합됐어?", "v4.130.7에서 뭐가 바뀌었어?", "— claude 위주로 하자", "10초로 바꿔",
                     "패널이 이상해\n\n— 왼쪽만", "`git diff --stat` 돌려봐", "/compact 하고 이어서",
                     "분석\n\n— claude 가 낫다고 봄", "msg_delivery delivery_failed delivery-pipeline 버그", "arr[0a] = x",
                     "[알림] 이거 뭐야", "rt-ba93bade3e28bb77 어떻게 됐어?", "c785fd5c 확인해줘", "21:30까지 끝내"):
            self.assertEqual(recall.search_text(said), said)
        self.assertEqual(recall.search_text("~/proj/myapp/ 빌드 깨짐").split(), ["myapp", "빌드", "깨짐"])

    def words(self, said):
        return [word for word in recall.search_text(said).split() if any(c.isalnum() for c in word)]

    def test_a_folder_keeps_its_name_when_the_sentence_goes_on_after_its_slash(self):
        for said, words in (("/srv/data/SR_CorrNet/를 확인해", ["SR_CorrNet", "를", "확인해"]),
                            ("~/.config/hearting/에는 쓰지 마", ["hearting", "에는", "쓰지", "마"]),
                            ("~/프로젝트/회의록 봐줘", ["프로젝트", "회의록", "봐줘"]),
                            ("/srv/data/runs/log.txt를 확인해", ["log.txt를", "확인해"])):
            self.assertEqual(self.words(said), words)

    def test_an_address_keeps_its_last_name_and_number(self):
        for said, words in (("https://github.com/o/repo/pull/2788 이거 병합해", ["repo", "#2788", "이거", "병합해"]),
                            ("https://github.com/o/repo/pull/2788/files#diff-1 봐줘", ["repo", "#2788", "봐줘"]),
                            ("https://github.com/o/repo?tab=readme 봐줘", ["repo", "봐줘"]),
                            ("이 링크https://example.com/x,그리고결제오류", ["이", "링크", "x", "그리고결제오류"]),
                            ("https://notes.example.app 안 열려", ["notes.example.app", "안", "열려"]),
                            ("http://localhost:3110 열어줘", ["열어줘"]), ("http://127.0.0.1:3110/ 열어줘", ["열어줘"])):
            self.assertEqual(self.words(said), words)
        long = "패널 테두리 색을 고쳤습니다. " * 20 + "https://github.com/o/repo/pull/2788"
        self.assertEqual(self.words(long)[-2:], ["repo", "#2788"], "a long message keeps the number too")

    def test_only_the_tag_of_a_sign_is_taken_off(self):
        self.assertEqual(self.words("설치해\n— [de] 창은 끄지마"), ["설치해", "창은", "끄지마"])
        self.assertEqual(self.words("설치해\n\n— [de]"), ["설치해"])

    def test_a_long_text_that_only_opens_blocks_is_not_read_as_a_notice(self):
        import human_wait_state as waits
        import session_tidy
        slow = AssertionError("a reader that slows down on such a text was given all of it")
        size = recall.MAX_SEARCH_CHARS
        for text in ("<system-reminder>" * size + "</x>", "↳ " + "(peer-from: a " * size, "(runtime-from: a " * size):
            with mock.patch.object(session_tidy, "runtime_turn_source", side_effect=slow), \
                    mock.patch.object(recall, "_peer", side_effect=slow):
                self.assertEqual(recall.query("claude", "s", text)[0], "search")
        self.assertLessEqual(size, 20000)
        self.assertEqual(waits.RECALL_NOTICE_CHARS, size)

    def test_a_prompt_that_is_only_a_path_address_or_id_is_searched_as_typed(self):
        for said in ("http://localhost:3110/", "rt-ba93bade3e28bb77", "c785fd5c", "docs/plans/", "1", "21:30",
                     "NativeSheet.kt"):
            self.assertEqual(recall.search_text(said), said)
        self.assertEqual(recall.search_text("tools/memory/mem.py"), "mem.py")
        self.assertEqual(recall.search_text("/srv/data/runs/"), "runs")
        self.assertEqual(recall.search_text("~/notes/roadmap.md 봐줘").split(), ["roadmap.md", "봐줘"])

    def test_wrapping_goes_and_the_message_inside_stays(self):
        for wrapped in ('\n\n<pasted_content id="5b5a">\n패널 테두리 색을 고쳤습니다\n</pasted_content id="5b5a">\n',
                        "[74 → 5f] 패널 테두리 색을 고쳤습니다\n\n— [74]\n\n— [74]",
                        "[지연 전달 — 원래 보낸 시각 2026-01-02 03:04, 약 16분 지연] (ref 2494b41e)\n패널 테두리 색을 고쳤습니다",
                        "[요청 rq-635495] 패널 테두리 색을 고쳤습니다",
                        "패널 테두리 색을 고쳤습니다 (peer-from: claude [ab] 이름 ; ref=" + "0" * 32 + ")",
                        "패널 테두리 색을 고쳤습니다 (http://localhost:3110)"):
            words = [word for word in recall.search_text(wrapped).split() if any(c.isalnum() for c in word)]
            self.assertEqual(words, ["패널", "테두리", "색을", "고쳤습니다"], wrapped)

    def test_a_long_message_loses_its_ids_and_loose_numbers(self):
        message = "패널 테두리 색을 고쳤습니다. " * 20
        text = recall.search_text(message + "(rt-ba93bade3e28bb77, c785fd5c, 03:35, 12.5) #2618 v4.130.7")
        self.assertEqual([word for word in text.split() if any(c.isdigit() for c in word)], ["#2618", "v4.130.7"])

    def test_line_ends_and_trailing_spaces_do_not_stall_it(self):
        for text in ("— claude says\r\n" * 26 + "end", ("\n— [ab] x" + " " * 20) * 200 + "\nz", "\n— [ab] " + " " * 15000 + "\nz"):
            began = time.monotonic()
            recall.search_text(text)
            self.assertLess(time.monotonic() - began, 5)

    def test_only_a_turn_of_runtime_blocks_is_skipped(self):
        reminder = "<system-reminder>\nstop hook\n</system-reminder>"
        for runtime in (NOTICE, NOTICE + "\n" + reminder, reminder):
            self.assertEqual(recall.query("claude", "s", runtime), ("skip", ""))
        action, text = recall.query("claude", "s", NOTICE + "\n이 알림은 왜 온 거야?")
        self.assertNotEqual(action, "skip")
        self.assertIn("이 알림은 왜 온 거야?", text or NOTICE + "\n이 알림은 왜 온 거야?")
        peer = '<agent-message from="a1b2">패널 색을 봐 주세요</agent-message>'
        self.assertEqual(recall.query("claude", "s", peer), ("search", "패널 색을 봐 주세요"))


class PromptBridgeEndToEndTest(unittest.TestCase):
    """The shared hook the three adapters call, against an isolated memory store."""

    def setUp(self):
        self.f = MessageQuestionFixture().__enter__()
        self.addCleanup(self.f.__exit__, None, None, None)
        self.env = {**os.environ, "PATH": SYSTEM_PATH, "MEM_STORE": str(self.f.root / "store"),
                    "MEM_RECALL_EVENTS": str(self.f.root / "events.jsonl"),
                    "MEM_RECALL_RECEIPTS": str(self.f.root / "receipts"),
                    "MEM_EXCHANGE_AUTO": "0", "MEM_EXCHANGE_REMOTE": "0", "AGENT_HOME": str(ROOT),
                    "MEM_PY": str(ROOT / "tools/memory/mem.py"),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        (self.f.root / "project").mkdir()
        subprocess.run([sys.executable, "-B", str(ROOT / "tools/memory/mem.py"), "add", "durable", "lesson",
                        LESSON, "--scope", "global", "--headline", "Turso 동기화 할당량 사고",
                        "--alias", "Turso", "--entity", "turso db export"],
                       cwd=self.f.root / "project", env=self.env, check=True, capture_output=True, timeout=30)

    def hook(self, prompt, sid, runtime="codex"):
        return subprocess.run(["bash", str(ROOT / "hooks/mem-recall-inject.sh"), "--prompt", prompt,
                               "--cwd", str(self.f.root / "project"), "--session-id", sid,
                               "--turn-id", "turn-" + sid, "--runtime", runtime, "--format", "text"],
                              cwd=str(ROOT), env=self.env, text=True, capture_output=True, timeout=60).stdout

    def events(self):
        path = self.f.root / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_direct_answer_finds_the_lesson_through_the_question(self):
        sid = "bridge-direct"
        self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        out = self.hook("1", sid)
        self.assertIn("Turso 동기화 할당량 사고", out)
        raw = (self.f.root / "events.jsonl").read_text()
        self.assertNotIn("Turso", raw, "telemetry keeps the query digest, not the question")
        self.assertNotIn(ANSWER, raw)

    def test_sealed_answer_finds_the_lesson(self):
        sid = "bridge-sealed"
        signal, envelope = self.f.ask("codex", sid, text=QUESTION, choices=[ANSWER, OTHER])
        self.f.submit(envelope, ANSWER, action="act-bridge")
        body, _ref, _recipient = self.f.prepare(signal)
        self.f.consume(signal, body)
        self.assertIn("Turso 동기화 할당량 사고", self.hook(body, sid))

    def test_secret_answer_leaves_no_query_digest(self):
        sid = "bridge-secret"
        self.f.ask("codex", sid, text="운영 토큰을 입력하세요", secret=True)
        before = len(self.events())
        for said in ("tok-SECRET-789", "↳ tok-SECRET-789"):
            self.assertEqual(self.hook(said, sid), "")
        self.assertEqual(len(self.events()), before, "nothing searched, so no digest of the secret")

    def test_an_undecided_prompt_is_not_searched_and_leaves_one_error_event(self):
        python = self.f.root / "python-without-the-helper"
        python.write_text('#!/bin/sh\ncase "$1" in *prompt_recall_query.py) exit 1 ;; esac\n'
                          f'exec "{sys.executable}" "$@"\n')
        python.chmod(0o700)
        said = "Turso 동기화 할당량"         # it would find the lesson
        for runtime in ("claude", "codex", "opencode"):
            sid = "undecided-" + runtime
            self.f.ask(runtime, sid, text="운영 토큰을 입력하세요", secret=True)
            questions = waits._questions_path(runtime, sid)
            kept = questions.read_text()
            for broken in ("the helper", "the question file"):
                with self.subTest(runtime=runtime, broken=broken):
                    self.env.pop("HEARTING_PYTHON", None)
                    if broken == "the helper":
                        self.env["HEARTING_PYTHON"] = str(python)
                    else:
                        questions.write_text("{broken")
                    before = self.events()
                    self.assertEqual(self.hook(said, sid, runtime), "")
                    (event,) = self.events()[len(before):]
                    self.assertEqual((event["event"], event["runtime"], event["query_sha256"], event["result_count"]),
                                     ("candidate-probe-error", runtime, "", 0))
                    self.assertIsNone(self.receipt(sid), "a prompt that was not searched leaves no receipt")
            questions.write_text(kept)
        # Not even the event can be written: the prompt goes on, silent.
        self.env.update(HEARTING_PYTHON=str(python), MEM_RECALL_EVENTS=str(self.f.root / "store" / "memory.db" / "x"))
        self.assertEqual(self.hook(said, "undecided-no-event"), "")

    def mem(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "tools/memory/mem.py"), *args],
                              cwd=self.f.root / "project", env=self.env, check=True, capture_output=True,
                              text=True, timeout=30).stdout

    def bridge(self, runtime, prompt, sid):
        """The hook as each adapter calls it: Claude's own payload, the other two through their launcher."""
        cwd = str(self.f.root / "project")
        if runtime == "claude":
            payload = {"hook_event_name": "UserPromptSubmit", "prompt": prompt, "cwd": cwd, "session_id": sid,
                       "turn_id": "turn-" + sid}
            out = subprocess.run(["bash", str(ROOT / "hooks/mem-recall-inject.sh")], input=json.dumps(payload),
                                 cwd=cwd, env=self.env, text=True, capture_output=True, timeout=60).stdout
            out = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""
        else:
            out = subprocess.run(["bash", str(ROOT / "adapters" / runtime / "bin/preflight.sh"), "candidates",
                                  prompt, cwd, sid, "turn-" + sid], cwd=cwd, env=self.env, text=True,
                                 capture_output=True, timeout=60).stdout
        return [line for line in out.splitlines() if line.startswith("- [")]

    def sent(self, runtime, sid, body, form):
        """``body`` as another session's text reaches this one: its sign (a tag, or the harness of a sender
        without one) or the long trailer."""
        peer, recipient = self.f.peer, {"harness": runtime, "session_id": sid}
        if form != "trailer":
            peer.note_display_ready(recipient)
        with mock.patch.object(peer, "peer_alias", return_value="[d4]" if form == "tag" else "[?]"):
            _text, ref = peer.prepare_peer_message(
                body, {"harness": "codex", "session_id": "sender-" + sid, "name": None}, recipient, defer=True)
        text = peer.pasted_text(peer._read_pending(ref))
        ending = {"tag": "\n\n— [d4]", "harness": "\n\n— codex", "trailer": ref + ")"}[form]
        self.assertTrue(text.endswith(ending), text)
        return text

    def test_another_sessions_text_is_offered_open_work_only_and_the_persons_words_as_before(self):
        self.mem("add", "working", "decision", "Turso 동기화 사본을 오늘 옮기는 중", "--headline", "Turso 동기화 옮기기 진행")
        self.mem("add", "working", "note", "Turso 동기화 약속은 지켰다", "--headline", "[이행 2026-12-24] Turso 동기화 확인")
        said = "Turso 동기화 할당량"
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime=runtime):
                typed = self.bridge(runtime, said, "typed-" + runtime)
                self.assertEqual(len(typed), 2)
                event = self.events()[-1]
                self.assertEqual((event["event"], event["sent_dropped_count"], event["place_dropped_count"]),
                                 ("candidate-probe", 0, 1))
                # A sign or a trailer no seal proves, or one sealed for another session: the person's own words.
                other = self.sent(runtime, "elsewhere-" + runtime, said, "tag")
                for n, text in enumerate((said + "\n\n— [d4]", said + " (peer-from: codex [d4] ; ref=" + "0" * 32 + ")", other)):
                    self.assertEqual(self.bridge(runtime, text, f"unproven-{n}-{runtime}"), typed)
                    self.assertEqual(self.events()[-1]["sent_dropped_count"], 0)
                for form in ("tag", "harness", "trailer"):
                    sid = f"sent-{form}-{runtime}"
                    text = self.sent(runtime, sid, said, form)
                    if runtime == "claude" and form == "tag":
                        text = f'\n\n<pasted_content id="5b5a">\n{text}\n</pasted_content id="5b5a">\n'
                    (line,) = self.bridge(runtime, text, sid)       # nothing fills the empty places
                    self.assertIn("옮기기 진행", line)
                    event = self.events()[-1]
                    self.assertEqual((event["runtime"], event["result_count"], event["sent_dropped_count"],
                                      event["place_dropped_count"]), (runtime, 1, 2, 0))

    def test_an_answer_the_runtime_carries_is_still_the_persons(self):
        """Neither a shared rule nor a record of a finished matter leaves the lines of a panel answer."""
        def shown(runtime, name):
            sid = f"answered-{runtime}-{name}"
            signal, envelope = self.f.ask(runtime, sid, text=QUESTION, choices=[ANSWER, OTHER])
            self.f.submit(envelope, ANSWER, action="act-" + sid)
            body, _ref, _recipient = self.f.prepare(signal)
            self.assertEqual(recall.query(runtime, sid, body)[0], "search")
            lines = "\n".join(self.bridge(runtime, body, sid))
            self.assertEqual(self.events()[-1]["sent_dropped_count"], 0)
            return lines

        for runtime in ("claude", "codex", "opencode"):
            self.assertIn("Turso 동기화 할당량 사고", shown(runtime, "rule"), runtime)
        self.mem("add", "working", "note", "Turso 복원 시험 약속은 지켰다", "--headline", "[이행 2026-12-24] Turso 복원 시험")
        for runtime in ("claude", "codex", "opencode"):
            self.assertIn("[이행 2026-12-24] Turso 복원 시험", shown(runtime, "finished"), runtime)

    def test_ordinary_prompt_without_questions_is_unchanged(self):
        out = self.hook("Turso 동기화 할당량", "bridge-plain")
        self.assertIn("Turso 동기화 할당량 사고", out)
        self.assertEqual(self.hook("unrelated words only", "bridge-plain-2"), "")

    def receipt(self, sid):
        key = hashlib.sha256(b"memory-recall-opportunity-v1\0" + sid.encode()).hexdigest()
        path = self.f.root / "receipts" / f"{key}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def test_every_runtime_leaves_a_receipt_when_nothing_is_worth_showing(self):
        for runtime in ("claude", "codex", "opencode"):
            for name, said in (("no-match", "unrelated words only"), ("a-number", "1"), ("fillers", "그거 좀 더 해주세요"),
                               ("only-a-path", "/srv/data/runs/")):
                sid = f"empty-{runtime}-{name}"
                self.assertEqual(self.hook(said, sid, runtime), "")
                self.assertEqual((self.receipt(sid) or {}).get("result_count"), 0, sid)
            sid = f"dash-{runtime}"
            self.assertIn("Turso 동기화 할당량 사고", self.hook("--help Turso 동기화 할당량", sid, runtime))
            for said in ("https://example.com/x --help", "--force"):
                sid = f"dash-{runtime}-{said[-6:]}"
                self.assertEqual(self.hook(said, sid, runtime), "")
                self.assertEqual((self.receipt(sid) or {}).get("result_count"), 0, said)
            notice = f"empty-{runtime}-notice"
            self.assertEqual(self.hook(NOTICE.replace("completed", "Turso"), notice, runtime), "")
            self.assertIsNone(self.receipt(notice), "a runtime notice is not searched")


if __name__ == "__main__":
    unittest.main()
