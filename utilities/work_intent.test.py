#!/usr/bin/env python3
"""The intent at the start of a route: read from the prompt file, the person's words kept once
beside the route and outside its identity, shared by every leg (WORKFLOW §0.4)."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import route_identity  # noqa: E402
import work_intent as WI  # noqa: E402
import work_start  # noqa: E402

HEADER = ("의도: 시작 때 의도를 한 번 고정한다.\n"
          "범위: /data/out에 결과 쓰기\n"
          "안 할 것: 새 게이트; 필수 입력\n"
          "완료: owner와 워커 지시문에 의도가 실린다.\n\n"
          "Seal the person's intent at compose. Then carry it.\n")


class DraftTest(unittest.TestCase):
    def test_header_lines_are_read_and_body_is_left(self):
        found = WI.draft(HEADER)
        self.assertEqual(found, {"intent": "시작 때 의도를 한 번 고정한다.", "scope": "/data/out에 결과 쓰기",
                                 "not_doing": ["새 게이트", "필수 입력"],
                                 "done": "owner와 워커 지시문에 의도가 실린다.", "basis": "header"})
        english = WI.draft("Intent: Keep one row.\n**Scope:** utilities/\nNot doing: new flags\nDone: test passes\n\nBody.")
        self.assertEqual((english["intent"], english["scope"], english["not_doing"]),
                         ("Keep one row.", "utilities/", ["new flags"]))

    def test_header_lines_are_kept_whole_and_every_not_doing_item_is_read(self):
        # The 300-character and three-item caps bounded a record sealed into the route on 11-02 and
        # dropped on 11-03; the reader kept them and cut the lines every worker received.
        intent = "단계 작업자가 과제 글 전체를 받는다. " * 15 + "TAIL"
        found = WI.draft(f"의도: {intent}\n안 할 것: 하나; 둘; 셋; 넷째 항목\n\nBody.")
        self.assertEqual(found["intent"], " ".join(intent.split()))
        self.assertGreater(len(found["intent"]), 300)
        self.assertEqual(found["not_doing"], ["하나", "둘", "셋", "넷째 항목"])
        route = {"route_id": "rt-cccccccccccccccc", "artifact_root": "/nonexistent",
                 "work_request": {"text": f"의도: {intent}\n안 할 것: 하나; 둘; 셋; 넷째 항목\n\nBody.",
                                  "owner_harness": None}}
        card = WI.card_lines(route)
        self.assertLessEqual(len(card[0]), len("  [의도] ") + 160)                # the card keeps its own caps
        self.assertTrue(card[0].endswith("…"))
        self.assertIn("안 할 것 하나; 둘; 셋; 외 1개(route·owner 지시문에 전부)", card[1])   # three on the card
        self.assertNotIn("넷째 항목", card[1])
        self.assertIn("- Intent: " + " ".join(intent.split()) + "\n", WI.prompt_block(route))
        self.assertIn("- Not doing: 넷째 항목\n", WI.prompt_block(route))

    def test_not_doing_overflow_uses_its_own_more_key(self):
        # The card's two overflow counts (parallel legs, not-doing items) each
        # carry their own label key; sharing one key coupled their wording.
        seen = []

        def spy(key, **fields):
            seen.append(key)
            return WI._KO_LABELS[key].format(**fields) if key in WI._KO_LABELS else key

        route = {"route_id": "rt-cccccccccccccccc", "artifact_root": "/nonexistent",
                 "work_request": {"text": "의도: 일을 한다.\n안 할 것: 하나; 둘; 셋; 넷째 항목\n\nBody.",
                                  "owner_harness": None}}
        WI.card_lines(route, t=spy)
        self.assertIn("route.intent.more", seen)
        self.assertNotIn("route.card.split_more", seen)

    def test_a_why_line_is_read_between_the_other_lines_and_is_never_required(self):
        # A label the reader does not know ends the header, so `왜:` has to be one it knows: the
        # lines written after it still count.
        found = WI.draft("의도: 한 줄만 남긴다.\n왜: 배포 전에 한 번 보려고 (짐작)\n범위: utilities/\n"
                         "안 할 것: 새 게이트\n완료: 시험 통과\n\nBody.")
        self.assertEqual(found, {"intent": "한 줄만 남긴다.", "why": "배포 전에 한 번 보려고 (짐작)",
                                 "scope": "utilities/", "not_doing": ["새 게이트"], "done": "시험 통과",
                                 "basis": "header"})
        english = WI.draft("Intent: Keep one row.\nWhy: reviewers lose the second row\nPurpose: a later line\n"
                           "Done: test passes\n\nBody.")
        self.assertEqual((english["why"], english["done"]), ("reviewers lose the second row", "test passes"))
        for label in ("이유", "목적", "Purpose", "**Why**"):
            self.assertEqual(WI.draft(f"Intent: x\n{label}: for the release note\n\nBody.")["why"],
                             "for the release note", label)
        self.assertNotIn("why", WI.draft(HEADER))                      # absent stays absent
        self.assertEqual(WI.draft("왜: 릴리스 노트용\n\nFix the row. More.")["intent"], "Fix the row.")

    def test_answer_first_leg_keeps_the_original_intent_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            intent = root / "shards/frame/intent.md"
            intent.parent.mkdir(parents=True)
            intent.write_text("The user's answers take precedence.\nOnly train E on gpu-host 0.\n")
            for request in (HEADER, "Fix the question guidance. Keep the existing lifecycle."):
                route = {"route_id": "rt-intent-fixture", "artifact_root": str(root),
                         "work_request": {"text": request}}
                task = work_start._leg_task_text(route, root, root, [], {},
                                                {"given": [], "execution_scope": "complete"}, actor_kind="user")
                self.assertTrue(task.startswith("## Agreed intent"))
                self.assertLess(task.index("Only train E"), task.index("## Original work request"))
                self.assertEqual(WI.draft(task), WI.draft(request))
                self.assertEqual(WI._split_header(task)[0], WI._split_header(request)[0])

    def test_a_header_after_a_title_and_person_words_is_read(self):
        # A task file may open with a title or the person's words; the first
        # label block within the first 40 lines is still its header.
        found = WI.draft("# 제목\n사용자 말씀: 처음에 설정한 목표를 명심한다.\n"
                         "의도: 맡은 일을 한다.\n왜: 이유가 보여야 한다.\n완료: 시험이 통과한다.\n\n"
                         "Body first sentence.")
        self.assertEqual(found, {"intent": "맡은 일을 한다.", "why": "이유가 보여야 한다.",
                                 "done": "시험이 통과한다.", "basis": "header"})
        english = WI.draft("A title\nIntent: Keep one row.\nWhy: reviewers see the reason\n"
                           "Done: test passes\n\nBody.")
        self.assertEqual((english["intent"], english["why"], english["done"], english["basis"]),
                         ("Keep one row.", "reviewers see the reason", "test passes", "header"))
        # A blank line between label lines does not end the block.
        blanked = WI.draft("의도: X\n\n왜: Y\n완료: Z\n\nBody.")
        self.assertEqual((blanked["intent"], blanked["why"], blanked["done"]), ("X", "Y", "Z"))
        shifted = WI.draft("# 제목\n의도: X\n\n왜: Y\n\nBody.")
        self.assertEqual((shifted["intent"], shifted["why"]), ("X", "Y"))
        # The lines before the header stay in the body the header leaves behind.
        parsed, body = WI._split_header("# 제목\n사용자 말씀\n의도: X\n왜: Y\n\nBody text.")
        self.assertEqual(parsed, {"intent": "X", "why": "Y"})
        self.assertEqual(body, "# 제목\n사용자 말씀\n\nBody text.")

    def test_no_label_line_in_the_first_40_lines_keeps_the_first_sentence_draft(self):
        prefix = "\n".join(f"설명 줄 {i}" for i in range(40))
        found = WI.draft(prefix + "\n의도: 늦은 의도\n왜: 늦은 이유\n\nBody.")
        self.assertEqual(found, {"intent": "설명 줄 0", "basis": "first-sentence"})
        # A block starting on the 40th line is still inside the first 40 lines.
        near = "\n".join(f"설명 줄 {i}" for i in range(39))
        found = WI.draft(near + "\n의도: 막내 의도\n왜: 막내 이유\n\nBody.")
        self.assertEqual((found["intent"], found["why"], found["basis"]),
                         ("막내 의도", "막내 이유", "header"))

    def test_without_header_the_first_sentence_is_a_marked_draft(self):
        found = WI.draft("Fix: the Fleet row repeats. Keep one row per session.\n")
        self.assertEqual(found, {"intent": "Fix: the Fleet row repeats.", "basis": "first-sentence"})
        partial = WI.draft("안 할 것: 게이트\n\nKeep one row per session. More.")
        self.assertEqual(partial["intent"], "Keep one row per session.")
        self.assertEqual(partial["not_doing"], ["게이트"])
        self.assertEqual(WI.draft("   "), {})

    def test_the_route_request_shape_is_unchanged(self):
        # Older runtimes read the same `work_request`; nothing new is sealed into it.
        with self.assertRaisesRegex(ValueError, "work-request-invalid"):
            work_start.validate_request({"text": "t", "owner_harness": None, "intent": {"intent": "x"}})

    def test_credentials_are_masked(self):
        text = ("이 ghp_" + "a" * 36 + " 토큰과 sk-" + "b" * 24 + " 로 push 해. "
                "Authorization: Bearer abc.def.ghi https://user:pw@example.com/x password=hunter2hunter2 "
                "AKIA" + "C" * 16)
        masked = WI.redact_secrets(text)
        for secret in ("ghp_", "sk-", "abc.def.ghi", "user:pw", "hunter2", "AKIA"):
            self.assertNotIn(secret, masked)
        self.assertIn("로 push 해", masked)


class OriginalExcerptTest(unittest.TestCase):
    """The person's words come from the session record at a person's prompt boundary only."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        self.env = {"XDG_STATE_HOME": str(self.root / "state"), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                    "AGENT_DISPATCH_CALLER_HARNESS": "claude", "CLAUDE_CODE_SESSION_ID": self.sid,
                    "HOME": str(self.root)}
        patch = mock.patch.dict(os.environ, self.env, clear=False)
        patch.start()
        self.addCleanup(patch.stop)
        self.transcript = self.root / "claude/projects/p" / f"{self.sid}.jsonl"
        self.transcript.parent.mkdir(parents=True)

    def prompt_boundary(self, origin=None, text=None):
        import session_tidy
        seat = session_tidy.resolve_seat("claude", str(self.cwd), dict(self.env), self.sid, "")
        if text is not None:
            session_tidy._run_hook("claude", "prompt", self.sid, cwd=str(self.cwd), env=dict(self.env),
                                   prompt_text=text, render_context=False)
            return session_tidy.read_prompt_seq(seat)
        seq = session_tidy.bump_prompt_seq(seat, "claude", self.sid, time.time())
        if origin is not None:
            path = session_tidy._prompt_seq_path(session_tidy.session_seat(seat, "claude", self.sid))
            data = json.loads(path.read_text())
            data["request_origin"] = origin
            path.write_text(json.dumps(data))
        return seq

    def rows(self, *rows):
        self.transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def user(self, text, **extra):
        return {"type": "user", "message": {"role": "user", "content": text}, **extra}

    def excerpt(self, env=None):
        return WI.original_excerpt(str(self.cwd), dict(env or self.env))

    def test_the_latest_person_prompt_is_read_and_bounded(self):
        text = "사용자의 의도가 맞는지 체크하는 건 중요해 " + "가" * 700
        self.prompt_boundary(text=text)
        self.rows(self.user("an older prompt"),
                  {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}},
                  self.user(text), self.user("unrelated later transcript write"),
                  self.user([{"type": "tool_result", "content": "tool"}]),
                  self.user("<system note>", isMeta=True))
        excerpt = self.excerpt()
        self.assertTrue(excerpt.startswith("사용자의 의도가 맞는지"))
        self.assertEqual(len(excerpt), WI.MAX_ORIGINAL_CHARS)

    def test_a_bare_card_answer_has_no_request_quote(self):
        # Codex/OpenCode answer the plain-text card in the conversation; Claude's goes through a tool.
        self.prompt_boundary(text="진행")
        self.rows(self.user("로그인 API를 만들고 시험해 줘"),
                  {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "[의도 확인]"}]}},
                  self.user("진행"), self.user("  진행(권장) "), self.user("ok."))
        self.assertEqual(self.excerpt(), "")
        self.rows(self.user("<task-notification>\n<task-id>x</task-id>"), self.user("진행"))
        self.assertEqual(self.excerpt(), "")              # what precedes the answer is not the person's

    def test_peer_runtime_or_unknown_boundaries_leave_the_excerpt_out(self):
        self.rows(self.user("a person's words"))
        self.assertEqual(self.excerpt(), "")  # no boundary yet
        self.prompt_boundary(origin={"kind": "peer", "transfer_ref": "ref"})
        self.assertEqual(self.excerpt(), "")
        self.prompt_boundary()
        self.rows(self.user("<task-notification>\n<task-id>x</task-id>"))
        self.assertEqual(self.excerpt(), "")
        self.rows(self.user("words\n(peer-from: b6 · ref)"))
        self.assertEqual(self.excerpt(), "")
        ambiguous = {**self.env, "CODEX_THREAD_ID": "thread"}
        del ambiguous["AGENT_DISPATCH_CALLER_HARNESS"]
        self.rows(self.user("a person's words"))
        self.assertEqual(self.excerpt(ambiguous), "")

    def test_a_pasted_token_never_reaches_the_record(self):
        self.prompt_boundary(text="push with ghp_" + "z" * 36 + " please")
        self.rows(self.user("push with ghp_" + "z" * 36 + " please"))
        self.assertEqual(self.excerpt(), "push with [redacted] please")

    def test_second_request_uses_its_own_boundary_for_all_three_adapters(self):
        import session_tidy
        for harness, key in (("claude", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID"),
                             ("opencode", "OPENCODE_SESSION_ID")):
            env = {k: v for k, v in self.env.items() if k != "CLAUDE_CODE_SESSION_ID"}
            env.update(AGENT_DISPATCH_CALLER_HARNESS=harness, **{key: self.sid})
            for text in ("First independent task", "Second independent task"):
                session_tidy._run_hook(harness, "prompt", self.sid, cwd=str(self.cwd), env=env,
                                       prompt_text=text, render_context=False)
                self.assertEqual(WI.original_excerpt(str(self.cwd), env), text)


class RecordTest(unittest.TestCase):
    """Once, beside the route, outside its identity; every leg reads its frame route's record."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.frame = {"route_id": "rt-aaaaaaaaaaaaaaaa", "artifact_root": str(self.root), "cwd": str(self.root),
                      "work_request": {"text": HEADER + '사용자: "처음 요청"\n', "owner_harness": None}}
        self.frame["route_hash"] = route_identity.route_hash(self.frame)
        parent = self.root / ".runtime/routes" / (self.frame["route_id"] + ".json")
        parent.parent.mkdir(parents=True)
        parent.write_text(json.dumps(self.frame))
        decision = self.root / "campaigns/c/cyc/artifacts/shards/frame/route-decision.json"
        decision.parent.mkdir(parents=True)
        decision.write_text(json.dumps({"decision": {"frame_route": {"route_id": self.frame["route_id"]}}}))
        self.leg = {"route_id": "rt-bbbbbbbbbbbbbbbb", "artifact_root": str(self.root), "cwd": str(self.root),
                    "work_request": {"text": HEADER, "owner_harness": None},
                    "route_plan": {"decision": str(decision.relative_to(self.root)), "digest": "sha256:" + "0" * 64,
                                   "index": 0}}

    def test_the_first_write_wins_and_the_route_identity_does_not_move(self):
        before = route_identity.route_hash(self.frame)
        with mock.patch.object(WI, "original_excerpt", return_value="처음 요청"):
            self.assertEqual(WI.seal_original(self.frame), "처음 요청")
        with mock.patch.object(WI, "original_excerpt", return_value="계속 해 줘 다음 말"):
            self.assertEqual(WI.seal_original(self.frame), "")      # the same compose again keeps the first
        self.assertEqual(WI.read_original(self.frame), "처음 요청")
        self.assertEqual(route_identity.route_hash(self.frame), before)
        self.assertNotIn("intent", self.frame["work_request"])

    def test_a_leg_shares_the_frame_record_and_never_reads_the_session(self):
        with mock.patch.object(WI, "original_excerpt", return_value="처음 요청"):
            WI.seal_original(self.frame)
        with mock.patch.object(WI, "original_excerpt", side_effect=AssertionError("a leg read the session")), \
             mock.patch.object(WI, "frame_reference", return_value=(self.root, self.frame["route_id"], self.frame["route_hash"])):
            self.assertEqual(WI.seal_original(self.leg), "")
            self.assertEqual(WI.read_original(self.leg), "처음 요청")
            self.assertEqual(WI.route_intent(self.leg)["original"], "처음 요청")
        self.assertEqual(WI.work_key(self.leg), self.frame["route_id"])
        self.assertIsNone(WI.work_key({**self.leg, "route_plan": {**self.leg["route_plan"], "decision": "missing.json"}}))


class ReadersTest(unittest.TestCase):
    def route(self, text, original=""):
        return {"route_id": "rt-cccccccccccccccc", "work_request": {"text": text, "owner_harness": None},
                "artifact_root": "/nonexistent"}

    def test_card_and_prompt_show_only_what_the_route_says(self):
        full = self.route(HEADER + '사용자: "체크해 줘"\n')
        self.assertEqual(WI.card_lines(full, original="체크해 줘"), [
            "  [의도] 시작 때 의도를 한 번 고정한다.",
            "    범위 /data/out에 결과 쓰기 · 안 할 것 새 게이트; 필수 입력 · 완료 owner와 워커 지시문에 의도가 실린다.",
            "    원문 \"체크해 줘\""])
        with mock.patch.object(WI, "read_original", return_value="체크해 줘"):
            block = WI.prompt_block(full)
        self.assertIn("Person's words (excerpt): \"체크해 줘\"", block)
        self.assertIn("- Scope: /data/out에 결과 쓰기", block)
        self.assertIn("- Not doing: 새 게이트", block)
        why = self.route(HEADER.replace("범위:", "왜: 워커가 목적을 모르고 방법을 고르지 않게 (짐작)\n범위:", 1))
        self.assertEqual(WI.card_lines(why)[:2], [
            "  [의도] 시작 때 의도를 한 번 고정한다.",
            "    왜 워커가 목적을 모르고 방법을 고르지 않게 (짐작)"])
        self.assertEqual(len(WI.card_lines(why)), 3)                   # the other fields keep their one line
        block = WI.prompt_block(why).splitlines()
        self.assertEqual(block[block.index("- Intent: 시작 때 의도를 한 번 고정한다.") + 1],
                         "- Why: 워커가 목적을 모르고 방법을 고르지 않게 (짐작)")
        self.assertNotIn("- Why:", WI.prompt_block(full))
        for label in ("목적", "Purpose", "Why", "이유"):               # a task that is one Why line
            alone = self.route(f"{label}: 로그인 버그를 고친다.")
            self.assertEqual(WI.card_lines(alone), ["  [의도] 왜 로그인 버그를 고친다."], label)
            self.assertEqual(WI.prompt_block(alone).splitlines()[1], "- Why: 로그인 버그를 고친다.", label)
        ui_text = WI._ui_text()
        self.assertEqual(WI.card_lines(why, t=ui_text.translator("en"))[1],
                         "    Why 워커가 목적을 모르고 방법을 고르지 않게 (짐작)")
        self.assertEqual({key: ui_text.text(key, "ko", **{name: "{" + name + "}" for name in
                                                          re.findall(r"\{(\w+)\}", label)})
                          for key, label in WI._KO_LABELS.items()}, WI._KO_LABELS)
        drafted = self.route("first. second")
        self.assertEqual(WI.card_lines(drafted), ["  [의도] first. (요청 첫 문장)"])
        self.assertIn("drafted from the request's first sentence", WI.prompt_block(drafted))
        for empty in ({"route_id": "rt-x"}, self.route("   ")):
            self.assertEqual(WI.card_lines(empty), [])
            self.assertEqual(WI.prompt_block(empty), "")


REPORT = """# 변경 보고: 의도 고정

## 1. 변경 개요
- compose가 의도를 봉인한다.
- 워커 지시문에 실린다.

## 2. 주요 변경
- utilities/work_intent.py

## 4. QA 요약
| 검사 | 결과 |
|---|---|
| work_intent.test.py | PASS |

## 4.5 결정 기록
- 자율 결정 없음

## 5. 실패 또는 건너뛴 단계
- 전체 시험은 서버 부하로 돌리지 않음

## 6. 후속
- 2주 뒤 전달 비율 확인. PR https://github.com/o/r/pull/12
"""


def declared_language(test, language):
    """Run `test` with an isolated preference path: `language` declared, or none (English default)."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    home = Path(tmp.name)
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / "xdg"), "CLAUDE_CONFIG_DIR": str(home / "claude")}
    patcher = mock.patch.dict(os.environ, env)
    patcher.start()
    test.addCleanup(patcher.stop)
    os.environ.pop("FLEET_NOW_LANG", None)
    if language:
        os.environ["FLEET_NOW_LANG"] = language


class CompletionSummaryTest(unittest.TestCase):
    """The runtime's close text: drawn from the sealed route and the report, never invented.

    These cases declare Korean; `CompletionSummaryLanguageTest` pins the English default."""

    def setUp(self):
        declared_language(self, "ko")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.route = {"route_id": "rt-5555555555555555", "capability": "autopilot-code",
                      "artifact_root": str(self.root),
                      "work_request": {"text": '의도: 의도를 고정한다\n\nBody. PR #12의 후속.\n사용자: "의도가 맞는지 체크하는 건 중요해"', "owner_harness": None}}
        record = self.root / ".runtime/intent/rt-5555555555555555.json"
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps({"schema": WI.RECORD_SCHEMA, "route_id": self.route["route_id"],
                                      "original": "의도가 맞는지 체크하는 건 중요해"}))
        self.report = self.root / "final_report.md"
        self.report.write_text(REPORT)
        self.route_file = self.root / "rt-5555555555555555.json"
        self.route_file.write_text(json.dumps(self.route))

    def _spec(self, text=None, publication=None, head="b" * 40, again=False, **route):
        """The line for this fixture's code route, started at `a…` and closed at `head`."""
        if text is not None:
            self.report.write_text(text)
        self.route_file.with_name(self.route_file.stem + ".outcome.json").write_text(json.dumps({"head_commit": head}))
        return WI.spec_line({**self.route, "source_commit": "a" * 40, **route}, self.route_file, publication, self.report,
                            WI.ui_translator(), again=again)

    def _shared_spec(self):
        reference = self.root / "shared/spec/ref_1/reference.json"
        reference.parent.mkdir(parents=True)
        reference.write_text('{"revisions": ["r1", "r2"]}')

    UNKNOWN = "명세: 확인 안 됨 — 바뀐 화면이나 동작이 PRD에 들어갔는지 적혀 있지 않습니다"

    def test_the_spec_line_is_one_line_on_top_of_the_cap_and_leaves_every_other_byte(self):
        self._spec()
        for report in (REPORT, "## 변경\n" + "- 아주 긴 줄 " * 90 + "\n## 검증\n" + "- 통과한 시험 " * 90 + "\n"):
            self.report.write_text(report)
            summary = lambda **kw: WI.completion_summary({**self.route, "source_commit": "a" * 40}, self.report,
                                                         route_file=self.route_file, **kw)
            original = summary()                                                # this project has no shared spec
            self.assertNotIn("명세:", original)
            (self.root / "shared/spec/ref_1").mkdir(parents=True, exist_ok=True)
            (self.root / "shared/spec/ref_1/reference.json").write_text("{}")
            text = summary()
            lines = text.splitlines()
            self.assertEqual(lines.index(self.UNKNOWN), next(i for i, line in enumerate(lines) if line.startswith("결과: ")) + 1)
            self.assertEqual(text.replace(self.UNKNOWN + "\n", ""), original)
            self.assertEqual(summary(closed_before=True), original)
            (self.root / "shared/spec/ref_1/reference.json").unlink()

    def test_a_confirmed_revision_names_its_prds_the_version_it_newly_states_and_moved_numbers(self):
        self._shared_spec()
        files = {"r1": {"memory/prd.md": "> **v78 2026-12-28** (a)\n", "peer/prd.md": "same\n", "tidy/prd.md": "old\n"},
                 "r2": {"memory/prd.md": "> **v78 2026-12-28** (a)\n> · **v79 2026-12-29** (b, see v90)\n"
                                         "```\n## v999 Template heading\n```\n",
                        "peer/prd.md": "same\n", "tidy/prd.md": "new\n", "tidy/_internal/versions/v3/prd.md": "old\n"}}
        inventory = lambda root, ref, rev: {"files": [{"path": k, "sha256": v} for k, v in files[rev].items()]}
        content = lambda root, ref, rev, name: mock.Mock(data=files[rev][name].encode())
        admitted = {"status": "admitted", "shared_reference_id": "ref_1", "shared_reference_revision_id": "r2"}
        with mock.patch("artifact_spec_storage.read_inventory", inventory), \
                mock.patch("artifact_spec_storage.read_file", content):
            self.assertEqual(self._spec("- spec-significance: 해당", publication=admitted, again=True),
                             "명세: 반영됨 — memory v79 · tidy")
            moved = {**admitted, "admission": {"spec_merge": {"evidence": {"renumbered": [
                {"path": "memory/prd.md", "from": "D-114", "to": "D-115"}]}}}}
            line = ("명세: 반영됨 — memory v79 · tidy · 번호 이동: memory/prd.md D-114 → D-115 "
                    "(코드와 시험에 적은 번호가 있으면 맞추세요)")
            self.assertEqual(self._spec(publication=moved), line)
            # The spec's own work is quiet unless a number moved; so is code work that changed no code.
            self.assertEqual(self._spec(publication=admitted, capability="autopilot-spec"), "")
            self.assertEqual(self._spec(publication=moved, capability="autopilot-spec"), line)
            self.assertEqual(self._spec(publication=admitted, head="a" * 40), "")
        self.assertEqual(self._spec(publication=admitted), "명세: 반영됨")       # confirmed, its files unreadable
        self.assertEqual(self._spec(publication={**admitted, "coverage": {"kind": "admitted-content"}}),
                         "명세: 반영됨 — 다른 작업이 올린 판에 같은 내용이 있음")

    def test_without_a_revision_the_workers_own_words_are_carried_unjudged(self):
        self._shared_spec()
        for text, words in (
                ("- `spec-significance: within-spec` (결함 수정, PRD 갱신 없음)", "within-spec (결함 수정, PRD 갱신 없음)"),
                ("- **spec-significance:** 해당합니다. 과제 지시에 따라 갱신은 감독이 합니다.",
                 "해당합니다. 과제 지시에 따라 갱신은 감독이 합니다."),
                ("앞 문장이다. PRD는 고치지 않았습니다(spec-significance: 결함 수정).", "PRD는 고치지 않았습니다(spec-significance: 결함 수정)."),
                ("## 명세는 고치지 않음\n앞 문장이다. 이 화면을 다루는 PRD가 없어 spec은 고치지 않았습니다.",
                 "이 화면을 다루는 PRD가 없어 spec은 고치지 않았습니다."),
                # The marked line stands before another sentence, wherever each is.
                ("PRD는 바꾸지 않았다.\n- spec-significance: 화면 순서가 바뀐다", "화면 순서가 바뀐다"),
                ("- spec-significance: PRD uses HEARTING_RECEIPT_V1 as a wire format.\n명세 판단: 전달 글은 그대로다",
                 "명세 판단: 전달 글은 그대로다"),
                ("- spec-significance: 기존 API_KEY=abcdef0123456789 동작", "기존 API_KEY=[redacted] 동작")):
            with self.subTest(text=text):
                self.assertEqual(self._spec(text), f"명세: 안 바꿈 — 작업자의 말: 「{words}」")
        long = self._spec("- spec-significance: " + "가나다라 " * 60)
        self.assertTrue(long.endswith("…」") and len(long) < 140, long)
        # Written beside the report, in the cycle's own summary, it counts as much.
        (self.root / "pipeline_summary.md").write_text("- spec-significance: 기존 명세 안\n")
        self.assertEqual(self._spec("보고", again=True), "명세: 안 바꿈 — 작업자의 말: 「기존 명세 안」")

    def test_nothing_written_is_said_once_and_no_spec_no_code_change_or_an_unreadable_source_adds_no_line(self):
        self.assertEqual(self._spec("바꾼 것과 시험만 적은 보고서"), "")             # this project has no shared spec
        self._shared_spec()
        self.assertEqual(self._spec(), self.UNKNOWN)
        self.assertEqual(self._spec(again=True), "")
        for quiet in ({"head": None}, {"head": "a" * 40}, {"capability": "autopilot-spec"}, {"capability": "unit"}):
            self.assertEqual(self._spec(**quiet), "", quiet)
        self.report.write_bytes(b"\xff\xfe spec-significance")
        self.assertEqual(self._spec(), "")
        self.assertEqual(WI.spec_line({}, None, {"status": "admitted"}, None, None), "")

    def test_unrelated_old_quote_and_preview_override_cannot_become_this_task_intent(self):
        route = {**self.route, 'work_request': {'text': 'Fix the completion summary'}}
        before = WI.record_path(route).read_bytes()
        text = WI.completion_summary(route, self.report)
        self.assertNotIn('원문', text)
        self.assertNotIn('unrelated recent utterance', str(WI.card_lines(route, original='unrelated recent utterance')))
        self.assertEqual(WI.record_path(route).read_bytes(), before)

    def test_numbers_never_turn_causes_files_or_passed_tests_into_other_fields(self):
        self.report.write_text('## 1. 원인\nroot cause only\n## 4. 주요 수정 사항\nchanged file\n'
                               '## 5. 실행한 시험\ntest PASS\n## 6. 알려진 한계\nClaude live not rerun\n')
        sections = WI.report_sections(self.report.read_text(), numbered=True)
        self.assertNotIn('root cause only', sections.get('changed', []))
        self.assertNotIn('changed file', sections.get('verified', []))
        self.assertIn('test PASS', sections.get('verified', []))
        self.assertNotIn('test PASS', sections.get('remaining', []))
        self.assertIn('Claude live not rerun', sections['limits'])

    def test_remaining_failure_changes_result_but_an_empty_marker_does_not(self):
        self.report.write_text("## 검증\npython3 tools/check.py\n\n## 남은 것\n- 없음\n")
        clean = WI.completion_summary(self.route, self.report)
        self.assertIn("결과: 완료", clean)
        self.assertNotIn("실패·못 한 것 있음", clean)
        self.report.write_text("## 검증\npython3 tools/check.py\n\n## 남은 것\n- 한글 내보내기 실패\n")
        unfinished = WI.completion_summary(self.route, self.report)
        self.assertIn("끝남 — 실패·못 한 것 있음(아래)", unfinished)
        self.report.write_text("## 남은 것\n- 다른 프로젝트에도 기본으로 켤지는 사용자가 정해야 한다.\n")
        decision = WI.completion_summary(self.route, self.report)
        self.assertIn("결과: 결정할 일 남음", decision)

    def _result(self, text):
        self.report.write_text(text)
        return next(line for line in WI.completion_summary(self.route, self.report).splitlines()
                    if line.startswith("결과:"))

    def test_the_reviewed_six_reports_keep_failures_and_never_fail_a_success(self):
        # The PR #1563 review's six reports: two failures stay failures; a success whose only
        # leftovers are follow-ups or a "nothing failed (errors: 0)" line is done.
        base = ("# 변경 보고\n- **날짜**: 2026-11-12 | **상태**: {0}\n\n## 1. 변경 개요\n- 이름 규칙을 바꿨다\n\n"
                "## 4. QA 요약\n{1}\n\n## 5. 실패·건너뛴 단계\n{2}\n\n## 6. 후속 작업\n{3}\n")
        passed = "- 단위 시험 40개 통과"
        failed = "결과: 끝남 — 실패·못 한 것 있음(아래)"
        for case, expected in (
                (("❌", "- 단위 시험 40개 중 3개 실패", "- 한글 파일 이름 내보내기가 깨진다. 아직 고치지 못했다",
                  "- 인코딩 처리 수정 후 재시험"), failed),
                (("⚠️", passed, "- 부하 시험은 장비가 없어 돌리지 않았다(미실행)", "- 장비가 생기면 부하 시험"), failed),
                (("✅", passed, "없음", "없음"), "결과: 완료"),
                (("✅", passed, "없음", "- (선택) README에 새 이름 예시를 한 줄 더하면 좋다"), "결과: 완료 · 후속 있음(아래)"),
                (("✅", passed, "- 실패한 단계 없음 (errors: 0)", "없음"), "결과: 완료"),
                (("✅", passed, "없음", "- 다음에 오류 메시지 문구를 다듬을 수 있다"), "결과: 완료 · 후속 있음(아래)")):
            with self.subTest(case=case):
                self.assertEqual(self._result(base.format(*case)), expected)

    def test_zero_and_negated_failure_marks_are_not_failures(self):
        for line in ("실패한 단계 없음", "errors: 0", "FAIL=0", "0 failed", "오류가 없었다", "실패 0건",
                     "no failures", "실패가 아니다", "없음 — 모든 단계를 수행했다"):
            self.assertIsNone(WI._failure_kind(line), line)
        for line in ("시험 3개 실패", "3 failed", "실패했고 대안 없음", "실패한 시험의 로그 없음", "부하 시험 skipped"):
            self.assertEqual(WI._failure_kind(line), "failure", line)
        t = WI.ui_translator()
        self.assertEqual(WI._verified_summary(["`python3 tools/run-tests.py --select a` → PASS=20 FAIL=0"], t),
                         "명령 1개 · 통과 1 · 실패 0")
        self.assertEqual(WI._verified_summary(["pytest -q → 40 passed, 0 failed", "pytest -q → 3 failed"], t),
                         "명령 2개 · 통과 1 · 실패 1")

    def test_a_failure_that_cannot_be_told_apart_points_at_the_report(self):
        check = "결과: 완료 — 보고서의 남은 것 확인(아래)"
        for line in ("review round-1 FAIL을 교정으로 닫았다", "읽기 실패 시 알림이 나갈 수 있다",
                     "baseline에도 있던 실패(이 diff와 무관)", "문서 갱신은 다음 PR에서 한다"):
            with self.subTest(line=line):
                self.assertEqual(self._result(f"## 검증\n- 시험 통과\n\n## 5. 실패·건너뛴 단계\n- {line}\n"), check)
        self.assertEqual(self._result("## 5. 실패·건너뛴 단계\n- 아직 고치지 못했다: 읽기 실패 시 알림이 나간다\n"),
                         "결과: 끝남 — 실패·못 한 것 있음(아래)")
        # A limit or risk is shown but never asserts a failure; an unverified heading does.
        self.assertEqual(self._result("## 알려진 한계\n- 실제 창 확인 미실행\n"), check)
        self.assertEqual(self._result("## 남은 위험\n- 부하에서 1회 실패\n"), check)
        self.assertEqual(self._result("## 미검증·한계\n- 실제 창 확인 미실행\n"), "결과: 끝남 — 실패·못 한 것 있음(아래)")
        # A failed check row is counted on the checks line and points at the report; so does a
        # verification line that names a failure, whichever round it belongs to.
        self.report.write_text("## 검증\n- `pytest -q` → 3 failed\n\n## 5. 실패·건너뛴 단계\n없음\n")
        text = WI.completion_summary(self.route, self.report)
        self.assertIn(check, text)
        self.assertIn("검증: 명령 1개 · 통과 0 · 실패 1", text)
        self.assertEqual(self._result("## 검증\n- round 1 FAIL, round 2 PASS\n\n## 5. 실패·건너뛴 단계\n없음\n"), check)

    def test_a_failure_or_unrun_check_written_only_in_verification_reaches_the_result_line(self):
        # The PR #1563 second review's forms C·C2·E·H2·L: the failed/skipped section says none.
        check = "결과: 완료 — 보고서의 남은 것 확인(아래)"
        failed = "결과: 끝남 — 실패·못 한 것 있음(아래)"
        ko = "## 4. QA 요약\n- {0}\n\n## 5. 실패·건너뛴 단계\n없음\n"
        en = "## 4. Verification\n- {0}\n\n## 5. Failed / Skipped Steps\n- none\n"
        for form, line, expected in (
                ("C", ko.format("단위 시험 20개 중 3개 실패"), check),
                ("C2", ko.format("전체 시험: PASS=17 FAIL=3"), check),
                ("E", ko.format("부하 시험을 돌리지 못했다"), failed),
                ("H2", en.format("Unit tests: 37 passed, 3 failed"), check),
                ("L", ko.format("오류 없음. 단 한글 이름 내보내기는 실패"), check),
                ("FAIL=0", ko.format("전체 시험: PASS=20 FAIL=0"), "결과: 완료"),
                ("실패 없음", ko.format("단위 시험 40개 통과, 실패 없음"), "결과: 완료"),
                ("X", ko.format("통과해서 보고 단계에서 다시 실행하지 않았다"), "결과: 완료")):
            with self.subTest(form=form):
                self.assertEqual(self._result(line), expected)
        for line in ("부하 시험을 돌리지 못했다", "e2e 시험을 실행하지 못했다", "부하 시험은 못 돌렸다", "부하 시험 실행 못 함",
                     "The e2e suite could not be run", "e2e tests could not run", "e2e tests couldn't run",
                     "live check unable to run here"):
            with self.subTest(line=line):
                self.assertEqual(WI.report_sections(f"## 검증\n- {line}\n").get("remaining"), [line])

    def test_bold_and_table_remaining_labels_are_read(self):
        for report in ("**남은 것:** 저장 오류를 고치지 못함\n",
                       "| 남은 것 | 저장 오류를 고치지 못함 |\n"):
            self.assertIn("저장 오류를 고치지 못함", WI.report_sections(report).get("remaining", []))

    def test_command_only_verification_is_summarized_without_a_cut_command(self):
        self.report.write_text("## 검증\npython3 tools/check-very-long-command --with-all-args\n")
        text = WI.completion_summary(self.route, self.report)
        self.assertIn("검증: 명령 1개", text)
        self.assertNotIn("check-very-long-command", text)

    def test_prose_that_only_starts_like_a_command_word_is_never_folded(self):
        for prose in ("Good coverage of the export path", "github 연동 확인 실패", "makes sure the file opens",
                      "Gopher scan 오류 3건"):
            self.assertFalse(WI._COMMAND_LINE.search(prose), prose)
            self.report.write_text(f"## 검증\n{prose}\npython3 tools/check.py 통과\n")
            text = WI.completion_summary(self.route, self.report)
            self.assertIn(prose, text)
            self.assertIn("명령 1개 · 통과 1 · 실패 0", text)

    def test_command_group_without_pass_or_fail_words_says_so(self):
        self.report.write_text("## 검증\npython3 tools/check.py\n")
        text = WI.completion_summary(self.route, self.report)
        self.assertIn("검증: 명령 1개 · 결과 표시 없음", text)
        self.assertNotIn("통과 0 · 실패 0", text)

    def _checks_and_result(self, rows):
        self.report.write_text("## 변경 개요\n- x\n\n## 검증\n" + "\n".join("- " + row for row in rows) + "\n")
        lines = WI.completion_summary(self.route, self.report).splitlines()
        return (next(line for line in lines if line.startswith("검증:")),
                next(line for line in lines if line.startswith("결과:")))

    def test_a_row_that_says_what_failed_before_the_fix_is_not_a_failure(self):
        passed = "`python3 tools/run-tests.py --select utilities/a.test.py`: 22 passed"
        for before in ("`bash hooks/x.test.sh`를 고치기 전 hook으로 돌리면 FAIL (PASS 21·FAIL 1), 고친 뒤 PASS 22·FAIL 0",
                       "python3 tools/run-tests.py --select utilities/b.test.py — 수정 전 코드에서 3 failed, 수정 후 12 passed",
                       "python3 tools/run-tests.py --select utilities/b.test.py: before the fix 1 failed; now 12 passed"):
            with self.subTest(before=before):
                checks, result = self._checks_and_result([passed, before])
                self.assertEqual(checks, "검증: 명령 2개 · 결과는 보고서에")   # their numbers cannot be told apart
                self.assertEqual(result, "결과: 완료")
        # A prose line about the failing-before check is not a failure either.
        self.assertEqual(self._checks_and_result([passed, "고치기 전에는 FAIL 이었다"])[1], "결과: 완료")

    def test_a_check_that_fails_now_is_still_seen_next_to_a_before_the_fix_row(self):
        failing = "`python3 tools/run-tests.py --select utilities/a.test.py`: 20 passed, 2 failed"
        before = "`bash hooks/x.test.sh`를 고치기 전 hook으로 돌리면 FAIL (PASS 21·FAIL 1), 고친 뒤 PASS 22·FAIL 0"
        checks, result = self._checks_and_result([before, failing])
        self.assertIn("확인", result)      # "완료 — 보고서의 남은 것 확인", never a clean "결과: 완료"
        self.assertNotEqual(result, "결과: 완료")
        # Without a before-the-fix row the failure is counted as before.
        checks, _result = self._checks_and_result([failing])
        self.assertEqual(checks, "검증: 명령 1개 · 통과 1 · 실패 1")

    def test_a_failure_now_on_the_same_row_as_the_before_the_fix_words_is_still_seen(self):
        # The before-fix clause is the evidence; a failure word outside it is a failure now, and
        # a word that only starts like the phrase ("변경 전체") is not the phrase at all.
        passed = "`python3 tools/run-tests.py --select utilities/a.test.py`: 22 passed"
        for row in ("`bash x.test.sh`: 고치기 전 FAIL 1, 고친 뒤에도 여전히 FAIL 1",
                    "`python3 tools/run-tests.py --select b`: 고친 뒤 20 passed, 2 failed (고치기 전 5 failed)",
                    "`pytest b`: before the fix 3 failed; after the fix 1 failed",
                    "`python3 tools/run-tests.py` 변경 전체 묶음: 40 passed, 2 failed",
                    "`python3 tools/run-tests.py` 구현 전반 시험: PASS 40 · FAIL 2",
                    "`python3 tools/run-tests.py --select s` (수정 전략 시험): FAIL 1",
                    "`pytest c`: 2 failed (fails without the patch too)",
                    "`python3 tools/run-tests.py` 수정하지 않은 모듈 시험 FAIL 1",
                    "로컬에서 FAIL 1건이 남는다. 수정 전 HEAD 파일에서도 똑같이 실패한다"):
            with self.subTest(row=row):
                result = self._checks_and_result([passed, row])[1]
                self.assertNotEqual(result, "결과: 완료")
                self.assertIn("확인", result)
        # Words that end the phrase (space, mark, particle, line end) are still the evidence.
        for row in ("`bash x.test.sh`: 수정 전에는 FAIL 1, 수정 후 PASS 22·FAIL 0", "`bash x.test.sh`: 수정 전 FAIL 1 · 수정 후 PASS 22",
                    "`bash x.test.sh`: 고치기 전(FAIL 1) 고친 뒤 PASS 22", "고치지 않은 코드로 돌리면 FAIL 이었다"):
            with self.subTest(row=row):
                self.assertEqual(self._checks_and_result([passed, row])[1], "결과: 완료")
        # A look-alike row is a row like any other: its numbers are counted.
        checks, _result = self._checks_and_result(["`python3 tools/run-tests.py` 변경 전체 묶음: 40 passed, 2 failed"])
        self.assertEqual(checks, "검증: 명령 1개 · 통과 1 · 실패 1")

    def test_two_results_inside_the_before_the_fix_words_or_a_failure_before_them_are_still_seen(self):
        # Outside the phrase the row reads as it would without it (a code span a particle follows
        # is a noun phrase, not a command); two results inside it cannot be told from a failure now.
        passed = "`python3 tools/run-tests.py --select utilities/a.test.py`: 22 passed"
        for row in ("`worker_home_retention`은 이 사본에서 8건 실패했으나, 고치기 전 main 사본에서도 같은 8건이 실패한다",
                    "`bash x.test.sh`: 고치기 전 FAIL 3 → FAIL 1",
                    "`bash x.test.sh`: 고치기 전 FAIL 1, 다시 돌려도 FAIL 1",
                    "`pytest b`: before the fix: 3 failed, with the fix: 1 failed",
                    "`pytest b`: pre-fix: 2 failed. post-fix: 1 failed",
                    "`bash x.test.sh`: 고치기 전 PASS 20 · FAIL 2, 고친 뒤 PASS 21 · FAIL 1"):
            with self.subTest(row=row):
                result = self._checks_and_result([passed, row])[1]
                self.assertNotEqual(result, "결과: 완료")
                self.assertIn("확인", result)
        # One result with its bracket, its diagnostics or a zero count is one statement: still evidence.
        for row in ("새 시험 3개: 고치기 전 3개 모두 FAIL — 진단 기록에 `worker home collision` ×4, `PermissionError` 확인. 고친 뒤 PASS.",
                    "두 시험은 고치기 전 소스(37e5a5a) 위에서 FAIL(2건), 고친 뒤 PASS.",
                    "`bash x.test.sh`: 고친 뒤 PASS 22·FAIL 0 (고치기 전 FAIL 1)",
                    "`bash x.test.sh`: 고치기 전 FAIL 1 (PASS 21·FAIL 0), 고친 뒤 PASS 22"):
            with self.subTest(row=row):
                self.assertEqual(self._checks_and_result([passed, row])[1], "결과: 완료")

    def test_command_line_with_only_an_error_word_is_not_zero_failures(self):
        self.report.write_text("## 검증\npython3 tools/check.py -> 오류 발생\n")
        text = WI.completion_summary(self.route, self.report)
        self.assertIn("명령 1개 · 통과 0 · 실패 1", text)
        self.report.write_text("## 검증\npython3 tools/check.py -> Traceback error\n")
        self.assertIn("실패 1", WI.completion_summary(self.route, self.report))
        self.report.write_text("## 검증\npython3 tools/check.py -> 오류 없음\n")
        negated = WI.completion_summary(self.route, self.report)
        self.assertIn("결과 표시 없음", negated)
        self.assertNotIn("실패 1", negated)

    def test_a_remaining_line_that_says_no_error_was_confirmed_is_not_a_failure(self):
        # A decision line that also says "오류 없음 확인" is a pending decision, not a failure.
        self.report.write_text("## 검증\npython3 tools/check.py 통과\n\n## 남은 것\n"
                               "- 오류 없음 확인 · 켤지는 사용자가 정해야 한다\n")
        self.assertIn("결과: 결정할 일 남음", WI.completion_summary(self.route, self.report))
        self.report.write_text("## 검증\npython3 tools/check.py 통과\n\n## 남은 것\n"
                               "- 오류 없음 확인, 배포는 미실행 · 켤지는 사용자가 정해야 한다\n")
        self.assertIn("실패·못 한 것 있음", WI.completion_summary(self.route, self.report))

    def test_a_field_the_report_does_not_state_adds_no_line_and_claims_nothing(self):
        self.report.write_text("## 검증\npython3 tools/check.py 통과\n")
        text = WI.completion_summary(self.route, self.report)
        self.assertIn("검증: 명령 1개 · 통과 1 · 실패 0", text)
        self.assertNotIn("남은 것", text)
        self.report.write_text("## 남은 것\n- 실기 확인\n")
        text = WI.completion_summary(self.route, self.report)
        self.assertIn("미검증·남은 것: 실기 확인", text)
        self.assertNotIn("검증:", text)
        self.assertNotIn("추출하지 못함", text)

    def test_what_a_report_says_it_did_not_do_is_shown_and_leaves_the_result_as_it_was(self):
        # The headings real reports use; before, each of them was only "could not be extracted".
        for title in ("못 한 것", "못한 것", "못 한 것 · 남은 것", "못 한 것과 남는 한계", "3. 못 한 것 (확인 넘김)", "못 하는 것",
                      "확인하지 못한 것", "확인하지 않은 것", "돌리지 못했거나 안 돌린 것", "확인 못 함", "미확인 (통과로 추정하지 않음)",
                      "실패하거나 건너뛴 단계", "남는 한계"):
            with self.subTest(title=title):
                self.report.write_text(f"## 검증\n- 시험 통과\n\n## {title}\n- 실제 창에서는 확인하지 않았습니다\n")
                lines = WI.completion_summary(self.route, self.report).splitlines()
                self.assertIn("미검증·남은 것: 실제 창에서는 확인하지 않았습니다", lines)
                self.assertIn("결과: 완료", lines)
        # Named anywhere in the title, as the review of this change and real reports have them.
        for title in ("못 고치거나 못 잰 것", "정리 · 남은 것", "경고 · 남은 것", "지킨 것 · 남은 것", "남긴 것", "넘긴 것 · 남는 틈",
                      "Open / not doing", "Handed-over / limits", "3. 알려진 문제", "발견한 문제", "Issues",
                      "Left unfixed / not verified", "이 항목을 닫아도 되는가 · 남는 것", "맥에서만 확인되는 것 (넘긴 확인)",
                      "설계와 다르게 한 곳 / 해결하지 않은 범위 / 확인하지 못한 것", "실행한 확인과 검증 인계", "검증 및 한계",
                      "CI · 새 head — **15/15가 아님 (13 pass · 1 fail)**", "4. 세지 못한 것 · 까닭", "주의 · 기록"):
            with self.subTest(title=title):
                self.report.write_text(f"## 검증\n- 시험 통과\n\n## {title}\n- CI는 실패했고 고치지 못했습니다.\n")
                lines = WI.completion_summary(self.route, self.report).splitlines()
                self.assertIn("미검증·남은 것: CI는 실패했고 고치지 못했습니다.", lines)
                self.assertIn("결과: 완료", lines)
        # A heading that already had a meaning keeps it.
        self.assertEqual(WI.report_sections("## 실패·못 한 것\n- a\n"), {"remaining": ["a"]})
        self.assertEqual(WI.report_sections("## 하지 않은 것\n- a\n"), {"follow_up": ["a"]})

    def test_a_title_that_only_tells_a_story_or_lists_a_clean_up_is_not_left_work(self):
        for title in ("등록부에서 하나도 못 지우던 문제", "잘못 이어받는 경우 — 재현 결과", "살아남은 변이 둘", "하네스 여유 점수에 남은 시간 반영",
                      "막는 지적 없음", "그 밖의 확인(문제 없음)", "No blocking issues", "✅ No issues", "남긴 원자료 (`raw/`)",
                      "🔴 Must-fix issues", "`utilities/a.py:12` — 읽지 않는다 (확인 못 함)", "② 「unverified」 알림 글의 앞·뒤",
                      "재현: 고침 전 실패 · 고친 뒤 통과"):
            with self.subTest(title=title):
                self.assertEqual(WI.report_sections(f"# 보고\n\n## {title}\n- 한 줄\n"), {})
        # The report's own title says what it is about; the same words on a later heading open the section.
        self.assertEqual(WI.report_sections("# 검토가 남긴 것\n- 한 줄\n"), {})
        self.assertEqual(WI.report_sections("# 보고\n\n# 검토가 남긴 것\n- 한 줄\n"), {"undone": ["한 줄"]})

    def test_left_work_takes_no_line_from_an_open_section_and_leads_with_what_is_left(self):
        # A row or a bold lead of a judged section stays what it was.
        self.assertEqual(WI.report_sections("## 남은 것\n| 병합·CI | 확인 못 함 |\n| 못 한 것 | b |\n"),
                         {"remaining": ["병합·CI | 확인 못 함", "못 한 것 | b"]})
        self.assertEqual(WI.report_sections("## 요약\n| 못 한 것 | b |\n| 거절된 짝을 알아보지 못함 | 3 |\n"), {"undone": ["b"]})
        # A bold lead inside the section is one more of its lines.
        self.report.write_text("## 검증\n- 시험 통과\n\n## 정리 · 남은 것\n- 임시 폴더는 지웠고 남은 프로세스는 0개다.\n"
                               "- 표를 다시 그렸다.\n\n**실제 창:** 확인하지 않았다.\n")
        self.assertIn("미검증·남은 것: **실제 창:** 확인하지 않았다. · 임시 폴더는 지웠고 남은 프로세스는 0개다. · 표를 다시 그렸다.",
                      WI.completion_summary(self.route, self.report).splitlines())

    def test_a_result_that_points_below_always_has_a_line_below(self):
        for checks in ("python3 a.test.py: 고치기 전 코드에서는 FAIL 3 · FAIL 1", "- 전체 시험은 실패 3건이 남아 있습니다"):
            with self.subTest(checks=checks):
                self.report.write_text(f"## 검증\n{checks}\n")
                lines = WI.completion_summary(self.route, self.report).splitlines()
                self.assertIn("결과: 완료 — 보고서의 남은 것 확인(아래)", lines)
                self.assertIn("검증·남은 것: 기계 요약 안 함 — 보고서 본문을 볼 것", lines)
        self.report.write_text("## 검증\n- 전체 시험은 실패 3건이 남아 있습니다\n\n## 남은 것\n- 실기 확인\n")
        self.assertNotIn("기계 요약 안 함", WI.completion_summary(self.route, self.report))   # a line stands below already

    def test_a_report_with_neither_checks_nor_judged_remaining_work_is_named_as_one_to_read(self):
        for body in ("## 변경 개요\n- a\n", "## 못 한 것\n- b\n", "본문만 있음\n", "## 변경 개요\n- a\n## 못 한 것\n- b\n"):
            with self.subTest(body=body):
                self.report.write_text(body)
                text = WI.completion_summary(self.route, self.report)
                self.assertIn("검증·남은 것: 기계 요약 안 함 — 보고서 본문을 볼 것", text)
                self.assertEqual("미검증·남은 것: b" in text, "못 한 것" in body)

    COMMAND = "/usr/bin/python3 /home/u/.local/share/hearting/current/utilities/capability-route.py correct --attempt-id att-1"

    def test_the_review_line_says_not_run_passed_or_none_yet_and_nothing_when_unknown(self):
        self.report.write_text("## 검증\n- 시험 통과\n")

        def review(value):
            return [line for line in WI.completion_summary(self.route, self.report, review=value).splitlines()
                    if line.startswith("검토:")]
        for lines, profile in ((0, "deep"), (42, "deep"), (50, "top")):
            self.assertEqual(review({"lines": lines, "profile": profile}),
                             [f"검토: 하지 않습니다 — 제품 코드 {lines}줄, {profile} 등급이 만듦"])
        for lines, profile in ((51, "deep"), (42, "balanced"), (42, "light"), (42, "balanced-deep"), (42, None)):
            self.assertEqual(review({"lines": lines, "profile": profile}),
                             [f"검토: 작업 안에는 아직 없음 — 제품 코드 {lines}줄. 필요하면 --unit qa/code-review로 한 번"])
        self.assertEqual(review({"passed": True}), ["검토: 작업 안에서 통과했습니다 — 다시 띄우지 않습니다"])
        for unknown in (None, {}, {"lines": None, "profile": "deep"}, {"passed": False}, {"lines": True}):
            self.assertEqual(review(unknown), [])

    def test_the_review_and_the_correction_line_stand_together_before_the_artifact(self):
        self.report.write_text("## 검증\n- 시험 통과\n\n## 남은 것\n- 실기 확인\n")
        text = WI.completion_summary(self.route, self.report, review={"lines": 42, "profile": "deep"}, correction=self.COMMAND)
        heads = [line.split(":", 1)[0] for line in text.splitlines()]
        self.assertEqual(heads[-5:], ["검증", "미검증·남은 것", "검토", "고칠 것이 나오면", "산출물"])
        self.assertIn(f"고칠 것이 나오면: {self.COMMAND} --message-file <글>", text.splitlines())
        self.assertNotIn("고칠 것이 나오면", WI.completion_summary(self.route, self.report, correction=""))
        # The readers of a summary find what they read, in a new one and in one sealed before these lines.
        old = "\n".join(line for line in text.splitlines() if not line.startswith(("검토:", "고칠 것이"))) \
              + "\n미검증·남은 것: 미검증·남은 일을 확실히 추출하지 못함 · 보고서 확인\n"
        self.assertEqual(WI.completion_line(text), WI.completion_line(old))
        self.assertTrue(WI.completion_line(text))
        self.assertEqual(WI.split_completion_summaries(text + old), [text, old])

    def test_the_new_lines_never_push_the_artifact_out_of_a_full_summary(self):
        long = "가" * 400
        report = self.root / ("r" * 120) / "final_report.md"
        report.parent.mkdir()
        report.write_text(f"## 바뀐 것\n- {long}\n\n## 검증\n- {long}\n\n## 남은 것\n- {long}\n")
        same_model = [(f"impl-review-{i}", "m" * 20, "same-model") for i in range(1, 12)]
        shown = set()
        for count in range(1, 12):
            with self.subTest(count=count):
                kw = dict(same_model=same_model[:count])
                before = WI.completion_summary(self.route, report, **kw)
                after = WI.completion_summary(self.route, report, review={"lines": 218, "profile": "deep"},
                                              correction=self.COMMAND, **kw)
                self.assertLessEqual(len(after.rstrip("\n")), WI.MAX_SUMMARY_CHARS)
                self.assertEqual(f"산출물: {report}" in after, f"산출물: {report}" in before)
                shown.add("고칠 것이 나오면" in after)
        self.assertEqual(shown, {True, False})   # both a summary with room and one without were tried

    def test_mixed_or_unknown_sections_never_claim_there_was_nothing_left(self):
        self.report.write_text('## 변경 개요\nknown change\n## 검증 및 한계\nPASS and unrun\n'
                               '## 다른 형식\nCI not observed\n')
        text = WI.completion_summary(self.route, self.report)
        self.assertNotIn('보고서에 따로 적힌 것 없음', text)
        self.assertIn('검증·남은 것: 기계 요약 안 함 — 보고서 본문을 볼 것', text)

    def test_findings_and_past_failure_headings_are_not_current_verification_or_remaining_work(self):
        text = '## 결함\n### F2 — 로컬 프로세스 생존 미검사\nsource explanation only\n## 초기 원격 반영 실패와 인계 기록 (인수 완료)\nold failed push\n## 실행한 검사\nobserved PASS\n'
        self.assertEqual(WI.report_sections(text, numbered=True), {'verified': ['observed PASS']})

    def test_explicit_unrun_checks_inside_verification_keep_their_own_field(self):
        sections = WI.report_sections('## 검증\nfocused checks PASS\n전체 시험은 180초 제한에서 중단, CI 미확인\n')
        self.assertEqual(sections['verified'], ['focused checks PASS'])
        self.assertEqual(sections['remaining'], ['전체 시험은 180초 제한에서 중단, CI 미확인'])

    def test_an_evidence_heading_is_not_the_checks(self):
        # A publish report's "근거" section lists the files the result rests on and a path alias.
        listed = "## 해결하지 않은 범위\n- 없음\n\n## 근거\nP/state.json, P/evidence/, P/run.log\n(P = /srv/run/publish-1)\n"
        spans = "## 해결하지 않은 범위\n- 없음\n\n## 근거\n`P/state.json`, `P/evidence/`\nP = /srv/run/publish-1\n"
        for label, report in (("file list and alias", listed), ("code spans", spans),
                              ("english", listed.replace("## 근거", "## Evidence"))):
            with self.subTest(label):
                self.assertNotIn("verified", WI.report_sections(report))
                self.report.write_text(report)
                lines = WI.completion_summary(self.route, self.report).splitlines()
                self.assertEqual([line for line in lines if line.startswith("검증:")], [])
                self.assertFalse([line for line in lines if "P/state.json" in line or "publish-1" in line])
        # A failure word in what the evidence describes is not a failed check.
        self.assertEqual(self._result("## 근거\n- 이전 시도는 실패했고 그 로그는 P/run.log\n\n## 남은 것\n- 없음\n"), "결과: 완료")
        # A section the report itself calls its checks is still read, next to an evidence section.
        both = "## 검증\npython3 tools/check.py 통과\n\n## 근거\nP/state.json\n"
        self.assertEqual(WI.report_sections(both), {"verified": ["python3 tools/check.py 통과"]})
        self.assertEqual(WI.report_sections("## 실행한 것\nobserved PASS\n## 근거\nP/run.log\n"), {"verified": ["observed PASS"]})
        self.assertEqual(WI.report_sections("## 검증 근거\nobserved PASS\n"), {"verified": ["observed PASS"]})

    def test_fenced_headings_and_unrecognized_subsections_do_not_leak_into_checks(self):
        text = '## 시험\nobserved PASS\n```md\n## 미검증\nnot a report section\n```\n#### File inventory\na.py\n'
        sections = WI.report_sections(text, numbered=True)
        self.assertEqual(sections, {'verified': ['observed PASS']})

    def test_numbered_report_gives_changes_checks_and_the_rest(self):
        (self.root / "rt-5555555555555555.outcome.json").write_text(json.dumps({"review_independence_degraded": ["review"]}))
        text = WI.completion_summary(self.route, self.report, route_file=self.route_file)
        lines = text.splitlines()
        self.assertEqual(lines[0], "[완료 요약] autopilot-code · route rt-5555555555555555")
        self.assertEqual(lines[1], "의도: 의도를 고정한다 (원문 \"의도가 맞는지 체크하는 건 중요해\")")
        self.assertTrue(lines[2].startswith("결과: 끝남 — 실패·못 한 것 있음(아래)"))
        self.assertEqual(lines[3], "바뀐 것: compose가 의도를 봉인한다. · 워커 지시문에 실린다.")
        self.assertIn("검증: 명령 1개 · 통과 1 · 실패 0", lines[4])
        self.assertNotIn("자율 결정", text)  # 4.5 is not the verification section
        self.assertIn("전체 시험은 서버 부하로 돌리지 않음", lines[5])
        self.assertIn("2주 뒤 전달 비율 확인", lines[5])
        self.assertEqual(lines[6], "독립 리뷰 없이 닫힌 노드: review")
        self.assertEqual(lines[7], f"산출물: {self.report}")  # the request body names PR #12 only as a reference
        self.assertNotIn("\n\n", text)

    def test_a_pr_the_report_names_is_carried_only_when_the_requests_title_names_it(self):
        # The report's follow-up line links pull/12; no verdict line or title names a PR.
        for request in ("PR #12 정리", "\nPR #12 정리\n\n본문 PR #13"):
            with self.subTest(request=request):
                route = {**self.route, "work_request": {"text": request, "owner_harness": None}}
                text = WI.completion_summary(route, self.report, route_file=self.route_file)
                self.assertTrue(text.splitlines()[-1].endswith(" · PR https://github.com/o/r/pull/12"))
        for request in ("Fix the summary", "PR #12와 PR #13 비교", "Fix the summary\n\nBody. Follows PR #12."):
            with self.subTest(request=request):
                route = {**self.route, "work_request": {"text": request, "owner_harness": None}}
                lines = WI.completion_summary(route, self.report, route_file=self.route_file).splitlines()
                self.assertEqual(lines[-1], f"산출물: {self.report}")

    def test_the_first_user_cycle_adds_the_artifact_list_line_before_the_artifact_line(self):
        cycle = self.root / "campaigns/2026-01-02_c/2026-01-02_alpha/artifacts"
        cycle.mkdir(parents=True)
        report = cycle / "final_report.md"
        report.write_text(REPORT, encoding="utf-8")
        (self.root / ".runtime/artifact-entrance.json").write_text(json.dumps({
            "schema": 1, "first_cycle_id": "cyc_x",
            "first_cycle_path": "campaigns/2026-01-02_c/2026-01-02_alpha",
        }), encoding="utf-8")
        lines = WI.completion_summary(self.route, report).splitlines()
        self.assertEqual(lines[-2], f"산출물 목록: {self.root / 'README.md'}")
        self.assertTrue(lines[-1].startswith("산출물: "))

    def test_a_report_outside_the_first_cycle_or_a_missing_record_adds_no_line(self):
        record = self.root / ".runtime/artifact-entrance.json"
        record.write_text(json.dumps({
            "schema": 1, "first_cycle_id": "cyc_x",
            "first_cycle_path": "campaigns/2026-01-02_c/2026-01-02_alpha",
        }), encoding="utf-8")
        self.assertNotIn("산출물 목록:", WI.completion_summary(self.route, self.report))
        record.unlink()
        self.assertNotIn("산출물 목록:", WI.completion_summary(self.route, self.report))

    def test_numbered_sections_of_other_documents_are_read_by_their_words_only(self):
        # The D3 design document: its section 4 is a priority table, not verification.
        research = {**self.route, "capability": "autopilot-research"}
        self.report = self.root / "D3-intent-check.md"
        self.report.write_text("# D3\n\n## 0. 결론\n- 요약\n\n### 2.1 바뀐 시점\n- 10/19\n\n"
                               "## 4. 우선순위와 첫 조각\n| 순서 | 할 일 |\n|---|---|\n| 1 | (a) |\n\n"
                               "## 5. 남은 불확실성\n- 휴리스틱이다\n")
        text = WI.completion_summary(research, self.report)
        self.assertNotIn("순서", text)
        self.assertNotIn("10/19", text)
        self.assertIn("미검증·남은 것: 휴리스틱이다", text)
        self.assertNotIn("검증:", text)
        strategy = "## 4. Key Arguments & Evidence\n- claim\n\n## 5. Related Work Strategy\n- cite\n"
        self.report.write_text(strategy)
        self.assertIn("기계 요약 안 함", WI.completion_summary(research, self.report))
        self.assertEqual(WI.report_sections(strategy, numbered=True), {})  # ordinal numbers carry no field meaning
        self.assertEqual(WI.report_sections(strategy), {})

    def test_completion_retains_unapplied_and_unknown_corrections_as_distinct_counts(self):
        text = WI.completion_summary(self.route, self.report, corrections={"undelivered": 2, "unknown": 1})
        self.assertIn("미반영 correct 2건", text)
        self.assertIn("전달 불명 correct 1건", text)
        self.assertIn("반영 여부 미확인", text)
        self.assertIn("자동 재전송 금지", text)

    def test_one_leg_of_a_plan_says_a_later_leg_remains(self):
        decision = self.root / "campaigns/c/cyc/artifacts/shards/frame/route-decision.json"
        decision.parent.mkdir(parents=True)
        decision.write_text(json.dumps({"decision": {"frame_route": {"route_id": "rt-aaaaaaaaaaaaaaaa"},
                                                     "proposal": {"legs": [{}, {}]}}}))
        plan = {"decision": str(decision.relative_to(self.root)), "digest": "sha256:" + "0" * 64}
        first = WI.completion_summary({**self.route, "route_plan": {**plan, "index": 0}}, self.report)
        self.assertIn("결과: 이 leg(1/2) 완료 — 다음 leg가 남음", first)
        reviewed = WI.completion_summary({**self.route, "capability": "audit", "route_plan": {**plan, "index": 0}}, self.report, assessment="FAIL")
        self.assertIn("이 leg(1/2) 완료 — 다음 leg가 남음", reviewed)
        self.assertIn("검토 완료 · 지적 사항 있음", reviewed)
        last = WI.completion_summary({**self.route, "route_plan": {**plan, "index": 1}}, self.report)
        self.assertIn("결과: 끝남 — 실패·못 한 것 있음(아래)", last)
        self.report.write_text("## 6. 후속\n- 2주 뒤 전달 비율 확인\n")
        followed = WI.completion_summary({**self.route, "route_plan": {**plan, "index": 0}}, self.report)
        self.assertIn("결과: 이 leg(1/2) 완료 — 다음 leg가 남음 · 후속 있음(아래)", followed)

    def plan_route(self, index, legs=2, **proposal):
        decision = self.root / "campaigns/c/cyc/artifacts/shards/frame/route-decision.json"
        decision.parent.mkdir(parents=True, exist_ok=True)
        decision.write_text(json.dumps({"decision": {"frame_route": {"route_id": "rt-aaaaaaaaaaaaaaaa"},
                                                     "proposal": {"legs": [{}] * legs, **proposal}}}))
        plan = {"decision": str(decision.relative_to(self.root)), "digest": "sha256:" + "0" * 64, "index": index}
        return {**self.route, "route_plan": plan}

    ITEMS = {"ids": ["d1", "d2"], "unmet": [], "unconfirmed": [], "texts": {"d1": "첫째를 한다", "d2": "둘째를 한다"}}

    def test_a_plans_later_results_and_unmet_or_unconfirmed_items_are_never_read_as_done(self):
        self.report.write_text("## 검증\npython3 tools/check.py 통과\n\n## 남은 것\n- 없음\n")
        last = self.plan_route(1)
        self.assertIn("결과: 완료", WI.completion_summary(last, self.report))                    # unchanged without both
        self.assertIn("결과: 완료", WI.completion_summary(last, self.report, leg_items=self.ITEMS))  # items all met
        outside = self.plan_route(0, legs=1, later=["출처 연결 집계", "정리"])
        text = WI.completion_summary(outside, self.report)
        self.assertIn("결과: 계획한 leg 완료 — 계획 밖에 남긴 결과 2건(아래)", text)
        self.assertIn("미검증·남은 것: 계획 밖: 출처 연결 집계 · 계획 밖: 정리", text)          # the report's "없음" is dropped
        middle = self.plan_route(0, later=["출처 연결 집계"])
        text = WI.completion_summary(middle, self.report)
        self.assertIn("결과: 이 leg(1/2) 완료 — 다음 leg가 남음\n", text)
        self.assertIn("계획 밖: 출처 연결 집계", text)
        unconfirmed = {**self.ITEMS, "unconfirmed": ["d2"]}
        text = WI.completion_summary(last, self.report, leg_items=unconfirmed)
        self.assertIn("결과: 끝남 — 확인 안 된 완료 조건 있음(아래)", text)
        self.assertIn("미검증·남은 것: d2 확인 안 됨: 둘째를 한다", text)
        self.assertIn("이 leg(1/2) 완료 — 다음 leg가 남음 · 끝남 — 확인 안 된 완료 조건 있음(아래)",
                      WI.completion_summary(middle, self.report, leg_items=unconfirmed))
        unmet = {**self.ITEMS, "unmet": ["d1"], "unconfirmed": ["d2"]}
        text = WI.completion_summary(last, self.report, leg_items=unmet)
        self.assertIn("결과: 끝남 — 실패·못 한 것 있음(아래)", text)
        self.assertIn("d1 미충족: 첫째를 한다 · d2 확인 안 됨: 둘째를 한다", text)
        # With `later` too, a failure leads and the results outside the plan still follow it.
        both = WI.completion_summary(self.plan_route(0, legs=1, later=["정리"]), self.report, leg_items=unmet)
        self.assertIn("결과: 끝남 — 실패·못 한 것 있음(아래)", both)
        self.assertIn("계획 밖: 정리", both)

    def test_runtime_remaining_items_stand_even_when_the_report_has_no_readable_sections(self):
        self.report.write_text("free text without headings\n")
        text = WI.completion_summary(self.plan_route(0, legs=1, later=["정리"]), self.report,
                                     leg_items={**self.ITEMS, "unmet": ["d1"]})
        self.assertIn("검증·남은 것: 기계 요약 안 함 — 보고서 본문을 볼 것", text)
        self.assertIn("미검증·남은 것: d1 미충족: 첫째를 한다 · 계획 밖: 정리", text)

    def test_the_requested_done_line_sits_under_the_intent_only_when_the_summary_has_room(self):
        route = {**self.route, "work_request": {"text": "의도: 의도를 고정한다\n완료: 두 결과를 모두 확인한다\n\nBody", "owner_harness": None}}
        lines = WI.completion_summary(route, self.report).splitlines()
        self.assertEqual(lines[2], "요청한 완료 기준: 두 결과를 모두 확인한다")
        self.assertTrue(lines[1].startswith("의도:"))
        self.assertTrue(any(line.startswith("산출물:") for line in lines))
        self.assertNotIn("요청한 완료 기준", WI.completion_summary(self.route, self.report))   # no `완료:` header
        # A summary that already fills the 1,600 characters leaves no room: the line is left out and the
        # artifact path stays the last line (the room check is the one the tier note uses).
        base = len(WI.completion_summary(self.route, self.report).rstrip("\n"))
        deep = self.root
        for _ in range(8):
            deep = deep / ("d" * 200)
            if base + len(str(deep)) - len(str(self.report)) + 200 > 1550:
                break
        deep.mkdir(parents=True)
        long_report = deep / "final_report.md"
        long_report.write_text(self.report.read_text())
        filler = 1550 - len(WI.completion_summary(self.route, long_report).rstrip("\n"))
        if filler > 0:
            deeper = deep / ("e" * min(filler, 200))
            deeper.mkdir()
            long_report = deeper / "final_report.md"
            long_report.write_text(self.report.read_text())
        asked = {"text": "의도: 의도를 고정한다\n완료: " + "다" * 90 + "\n\nBody", "owner_harness": None}
        asks = {**self.route, "work_request": asked}
        asks_not = {**self.route, "work_request": {**asked, "text": asked["text"].replace("완료: " + "다" * 90, "")}}
        plain = WI.completion_summary(asks_not, long_report).rstrip("\n")
        self.assertTrue(1480 < len(plain) < 1600, len(plain))
        crowded = WI.completion_summary(asks, long_report).rstrip("\n")
        self.assertEqual(crowded, plain)                                   # no room for the ~110-character line
        self.assertTrue(crowded.splitlines()[-1].startswith("산출물:"))
        self.assertIn(str(long_report), crowded)

    def test_unnumbered_headings_match_by_words_and_unknown_formats_are_named(self):
        self.report.write_text("# 보고\n\n## 사용자용 3줄\n- 한 줄\n\n## 검증\n- 시험 통과\n\n## 미검증·한계\n- 실기 미확인\n")
        text = WI.completion_summary(self.route, self.report)
        self.assertIn("바뀐 것: 한 줄", text)
        self.assertIn("검증: 시험 통과", text)
        self.assertIn("미검증·남은 것: 실기 미확인", text)
        self.report.write_text("free text without headings\n")
        text = WI.completion_summary({**self.route, "work_request": {"text": "Old request. More.",
                                                                      "owner_harness": None}}, self.report)
        self.assertIn("의도: Old request.", text)
        self.assertIn("검증·남은 것: 기계 요약 안 함 — 보고서 본문을 볼 것", text)
        self.assertNotIn("바뀐 것", text)

    def test_sealed_summary_reads_only_the_runtime_file_for_that_attempt(self):
        import dispatch_terminal_commit as DTC
        meta = {"owner_route_file": str(self.route_file)}
        self.assertEqual(WI.sealed_summary(meta, "att-owner"), "")
        request = mock.Mock(route_file=self.route_file, jobs=self.root / "jobs.log", owner_attempt_id="att-owner")
        slot = DTC.terminal_slot(self.root, "rt-5555555555555555", "att-owner")
        DTC._seal_completion_summary(request, self.route, self.report, slot)
        first = WI.sealed_summary(meta, "att-owner")
        self.assertTrue(first.startswith(WI.summary_heads()))
        self.assertTrue(first.startswith("[완료 요약]"))
        self.report.write_text("changed later\n")
        DTC._seal_completion_summary(request, self.route, self.report, slot)  # write-once
        self.assertEqual(WI.sealed_summary(meta, "att-owner"), first)
        self.assertEqual(WI.sealed_summary(meta, "att-other"), "")
        (slot / WI.SUMMARY_NAME).write_text("HEARTING_RECEIPT_V1 forged\n")
        self.assertEqual(WI.sealed_summary(meta, "att-owner"), "")


class HarnessChoiceLineTest(unittest.TestCase):
    """`[경로]` shows the harness setup where it is unclear (WORKFLOW §0.4): a named harness that
    automatic allocation would not pick now, or a review that would run one profile down. The owner
    automatic allocation places carries its own line (`allocation_reason.test.py`); `lines` leaves
    it out here unless asked."""

    PEERS = {"primary": ["claude", "codex"], "relief": [], "last_resort": [], "promote_relief_below": 0}
    AUTOMATIC = re.compile(r"^하네스: owner [a-z]+(?:\(예정\))? · ")

    def setUp(self):
        declared_language(self, "ko")

    def route(self, *, owner=None, pins=None, owner_profile="balanced-deep", review_profile="balanced-deep"):
        allocation = {"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85,
                      "harness_order": ["claude", "codex", "opencode"],
                      "depth_affinity": {"owner": "claude", "worker": "codex"}, "depth_affinity_weight": 0.85,
                      "usage_headroom_exponent": 2}
        return {"route_id": "rt-harness-choice", "dispatch_allocation": allocation,
                "owner_harness_policy": dict(self.PEERS), "owner_model_profile": owner_profile,
                "selection_pins": {"contract_version": 1, **(pins or {})},
                "work_request": {"text": "x", "owner_harness": owner},
                "nodes": [{"id": "impl-review", "kind": "review-worker", "dispatch_depth": 2,
                           "model_profile": review_profile, "harness_policy": dict(self.PEERS), "depends_on": []},
                          {"id": "one-shot", "kind": "capability-owner", "worker_type": "owner",
                           "dispatch_depth": 1, "depends_on": ["impl-review"]}]}

    def lines(self, route, scores, launches=None, enabled=("claude", "codex", "opencode"), automatic=False):
        found = WI.harness_choice_lines(route, scores=scores, launches=launches, enabled=enabled,
                                        counts={"claude": 0, "codex": 0, "opencode": 0})
        return found if automatic else [line for line in found if not self.AUTOMATIC.match(line)]

    def test_a_named_harness_shows_a_line_only_when_automatic_allocation_differs(self):
        named = self.route(owner="codex", review_profile="light")
        line = self.lines(named, {"claude": 94.0, "codex": 16.0, "opencode": None})
        self.assertEqual(line, ["하네스: owner codex(지정) · 지금 자동 배분이면 claude — 남은 사용량 codex 16% · claude 94%"])
        self.assertEqual(self.lines(self.route(owner="claude", review_profile="light"),
                                    {"claude": 94.0, "codex": 16.0, "opencode": None}), [])
        self.assertEqual(self.lines(named, {"claude": 94.0, "codex": None, "opencode": None}), [])
        review = self.route(pins={"review": {"harness": "codex", "model": None, "effort": None}})
        self.assertIn("하네스: review codex(지정)", self.lines(review, {"claude": 94.0, "codex": 16.0,
                                                                     "opencode": None})[0])

    def test_a_review_that_would_run_one_profile_down_shows_a_line(self):
        scores = {"claude": 94.0, "codex": 30.0, "opencode": None}
        lines = self.lines(self.route(), scores)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("검토: impl-review claude — 만든 쪽(one-shot)과 같은 "), lines[0])
        self.assertIn("(balanced)으로 · 등급 유지면 codex ", lines[0])
        self.assertIn("(이 route의 검토 모두)", lines[0])  # `--pin review=` places every review node
        self.assertTrue(lines[0].endswith("남은 사용량 claude 94% · codex 30%"), lines[0])

    def test_a_review_line_appears_only_with_a_harness_that_keeps_the_tier(self):
        # "Keep the tier" needs an enabled harness outside the usage gate on another model; without
        # one there is nothing to choose, so the line is left out.
        for case, scores, enabled in (("gated", {"claude": 94.0, "codex": 10.0, "opencode": None}, None),
                                      ("unknown", {"claude": 94.0, "codex": None, "opencode": None}, None),
                                      ("disabled", {"claude": 94.0, "codex": 30.0, "opencode": None},
                                       ("claude", "opencode"))):
            with self.subTest(case=case):
                kwargs = {"enabled": enabled} if enabled else {}
                self.assertEqual(self.lines(self.route(), scores, **kwargs), [])

    def test_a_named_harness_line_needs_a_clear_open_alternative(self):
        named = self.route(owner="codex", review_profile="light")
        for case, scores in (("equal", {"claude": 80.0, "codex": 80.0, "opencode": None}),
                             (f"within {WI.NEAR_EQUAL_USAGE_POINTS} points", {"claude": 80.0, "codex": 71.0, "opencode": None}),
                             ("automatic pick past the gate", {"claude": 15.0, "codex": 5.0, "opencode": None})):
            with self.subTest(case=case):
                self.assertEqual(self.lines(named, scores), [])
        self.assertEqual(len(self.lines(named, {"claude": 80.0, "codex": 60.0, "opencode": None})), 1)
        # a harness the user turned off is never the automatic pick the line proposes
        three = self.route(owner="claude", review_profile="light")
        three["owner_harness_policy"] = {"primary": ["claude", "codex", "opencode"], "relief": [],
                                         "last_resort": [], "promote_relief_below": 0}
        scores = {"claude": 20.0, "codex": 20.0, "opencode": 99.0}
        self.assertIn("자동 배분이면 opencode", self.lines(three, scores)[0])
        self.assertEqual(self.lines(three, scores, enabled=("claude", "codex")), [])

    def test_a_clear_setup_shows_nothing(self):
        scores = {"claude": 94.0, "codex": 30.0, "opencode": None}
        # another model already: the usual solo pair (owner balanced, review deeper)
        self.assertEqual(self.lines(self.route(owner_profile="balanced"), scores), [])
        # the owner that started ran another model than the review would
        launched = [{"receipt": "worker_type=owner\nadapter=codex\nmodel=gpt-6.1-terra\n"}]
        self.assertEqual(self.lines(self.route(), scores, launched), [])
        # a person-placed review is not an automatic one; an unknown gauge says nothing
        pinned = self.route(pins={"review": {"harness": "claude", "model": None, "effort": None}})
        self.assertFalse([line for line in self.lines(pinned, scores) if line.startswith("검토:")])
        self.assertEqual(self.lines(self.route(), {"claude": None, "codex": None, "opencode": None}), [])
        self.assertEqual(self.lines({"route_id": "rt-none", "nodes": []}, scores), [])
        # what stays is the owner automatic allocation places, and why
        self.assertEqual(self.lines(self.route(owner_profile="balanced"), scores, automatic=True),
                         ["하네스: owner claude(예정) · 남은 사용량이 더 많음 · 설정에서 더 많이 맡기는 쪽 — "
                          "남은 사용량 claude 94% · codex 30%"])

    def test_the_completion_summary_names_a_review_on_its_producers_model(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        report = root / "final_report.md"
        report.write_text("## 검증\npython3 tools/check.py\n")
        route = {"route_id": "rt-6666666666666666", "capability": "autopilot-code", "artifact_root": str(root),
                 "work_request": {"text": "의도: 검토 독립을 본다"}}
        self.assertNotIn("만든 쪽과 같은 모델", WI.completion_summary(route, report))
        text = WI.completion_summary(route, report, same_model=[
            ("impl-review", "gpt-6-luna", "same-model"), ("impl-review-alternative", "fable", "same-model-selected"),
            ("plan-check", "opus", "same-model-unchecked")])
        # Each reason says what was done: searched and found none, the person's choice, or just ran so.
        self.assertIn("만든 쪽과 같은 모델로 한 검토: impl-review (gpt-6-luna · 확인한 후보 중 쓸 수 있는 다른 모델 없음), "
                      "impl-review-alternative (fable · 고른 등급 · 모델 그대로), plan-check (opus · 같은 모델로 돎)",
                      text)


class CompletionSummaryLanguageTest(unittest.TestCase):
    """The completion summary is catalog text: English without a declaration, Korean when declared."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.route = {"route_id": "rt-5555555555555555", "capability": "autopilot-code",
                      "artifact_root": str(self.root),
                      "work_request": {"text": 'Intent: Seal the intent\n\nBody. Follows PR #12.\nUser: "check the intent"', "owner_harness": None}}
        record = self.root / ".runtime/intent/rt-5555555555555555.json"
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps({"schema": WI.RECORD_SCHEMA, "route_id": self.route["route_id"],
                                      "original": "check the intent"}))
        self.report = self.root / "final_report.md"
        self.report.write_text(REPORT)
        self.route_file = self.root / "rt-5555555555555555.json"
        self.route_file.write_text(json.dumps(self.route))
        (self.root / "rt-5555555555555555.outcome.json").write_text(
            json.dumps({"review_independence_degraded": ["review"]}))

    def summary(self, language, **kw):
        declared_language(self, language)
        return WI.completion_summary(kw.pop("route", self.route), kw.pop("report", self.report), **kw)

    def test_english_is_the_default_and_carries_no_korean_label(self):
        text = self.summary(None, route_file=self.route_file)
        lines = text.splitlines()
        self.assertEqual(lines[0], "[Completion summary] autopilot-code · route rt-5555555555555555")
        self.assertEqual(lines[1], "Intent: Seal the intent (original \"check the intent\")")
        self.assertTrue(lines[2].startswith("Result: Finished with failures or unfinished work"))
        self.assertTrue(lines[3].startswith("Changed: "))
        self.assertTrue(lines[4].startswith("Checks: "))
        self.assertTrue(lines[5].startswith("Unverified / remaining: "))
        self.assertEqual(lines[6], "Nodes closed without independent review: review")
        self.assertEqual(lines[7], f"Artifact: {self.report}")  # the request body names PR #12 only as a reference
        runtime_lines = lines[:3] + lines[6:7] + [lines[7].split(str(self.report))[0]]   # not the report's own words
        self.assertIsNone(re.search(r"[\uac00-\ud7a3]", "\n".join(runtime_lines)))

    def test_a_stage_the_start_record_stood_in_for_is_one_line(self):
        outcome = self.root / "rt-5555555555555555.outcome.json"
        for language, line in ((None, "Stood in for by the record the earlier run passed at its start, not run again: smoke"),
                               ("ko", "앞 실행이 시작할 때 통과한 기록으로 대신한 단계(새로 돌리지 않음): smoke")):
            with self.subTest(language=language):
                outcome.write_text(json.dumps({"terminal_gates": {"handoff": {"passed": True, "start_recorded": ["smoke"]}}}))
                lines = self.summary(language, route_file=self.route_file).splitlines()
                self.assertEqual(lines.count(line), 1, lines)
                for gates in (None, [], {"handoff": None}, {"handoff": {"passed": True}}, {"handoff": {"start_recorded": "smoke"}}):
                    outcome.write_text(json.dumps({"terminal_gates": gates}))
                    plain = self.summary(language, route_file=self.route_file).splitlines()
                    self.assertEqual(plain, [row for row in lines if row != line])

    def test_same_model_review_wording_names_the_checked_candidates(self):
        same_model = [("impl-review", "gpt-6-luna", "same-model"),
                      ("impl-review-alternative", "fable", "same-model-selected"),
                      ("plan-check", "opus", "same-model-unchecked")]
        english = self.summary(None, same_model=same_model)
        self.assertIn("Reviewed with the producer's own model: impl-review "
                      "(gpt-6-luna, no other usable model among the candidates checked), "
                      "impl-review-alternative (fable, the selected tier or model kept), "
                      "plan-check (opus, ran on the same model)", english)
        korean = self.summary("ko", same_model=same_model)
        self.assertIn("만든 쪽과 같은 모델로 한 검토: impl-review "
                      "(gpt-6-luna · 확인한 후보 중 쓸 수 있는 다른 모델 없음), "
                      "impl-review-alternative (fable · 고른 등급 · 모델 그대로), "
                      "plan-check (opus · 같은 모델로 돎)", korean)

    def test_every_fallback_line_is_english_by_default_and_korean_when_declared(self):
        research = {**self.route, "capability": "autopilot-research"}
        plan = {"decision": "d.json", "digest": "sha256:" + "0" * 64, "index": 0}
        decision = self.root / "d.json"
        decision.write_text(json.dumps({"decision": {"proposal": {"legs": [{}, {}]}}}))
        self.report.write_text("free text without headings\n")
        none = {**research, "route_plan": plan}
        english = self.summary(None, route=none)
        self.assertIn("Result: This leg (1/2) is done — a later leg remains", english)
        self.assertIn("Checks / remaining: no machine summary — read the report itself", english)
        korean = self.summary("ko", route=none)
        self.assertIn("결과: 이 leg(1/2) 완료 — 다음 leg가 남음", korean)
        self.assertIn("검증·남은 것: 기계 요약 안 함 — 보고서 본문을 볼 것", korean)
        self.report.write_text("## Changes\n- one\n")
        self.assertIn("Checks / remaining: no machine summary", self.summary(None, route=research))
        self.report.write_text("## Verification\n- python3 a.test.py: before the fix 1 failed; now 12 passed\n")
        extra = dict(route=research, review={"lines": 218, "profile": "deep"}, correction="run correct --attempt-id att-1")
        english = self.summary(None, **extra).splitlines()
        self.assertIn("Checks: 1 commands · results in the report", english)
        self.assertIn("Review: none inside this work yet — 218 lines of product code. "
                      "If needed, run one with --unit qa/code-review", english)
        self.assertIn("To fix something: run correct --attempt-id att-1 --message-file <file>", english)
        for review, line in (({"lines": 42, "profile": "deep"},
                              "Review: not run — 42 lines of product code, made at the deep tier"),
                             ({"passed": True}, "Review: passed inside this work — do not start another")):
            self.assertIn(line, self.summary(None, route=research, review=review).splitlines())
        self.assertIn("검증: 명령 1개 · 결과는 보고서에", self.summary("ko", route=research))
        self.report.write_text("## Changes\n- one\n")
        self.assertIn("Artifact: none", self.summary(None, route=research, report=None))
        self.assertIn("산출물: 없음", self.summary("ko", route=research, report=None))
        self.assertIn("Result: Done", self.summary(None, route=research))

    def test_the_sealed_summary_is_read_in_either_language(self):
        import dispatch_terminal_commit as DTC
        meta = {"owner_route_file": str(self.route_file)}
        for attempt, language, head in (("att-en", None, "[Completion summary]"), ("att-ko", "ko", "[완료 요약]")):
            declared_language(self, language)
            slot = DTC.terminal_slot(self.root, "rt-5555555555555555", attempt)
            DTC._seal_completion_summary(mock.Mock(route_file=self.route_file), self.route, self.report, slot)
            self.assertTrue(WI.sealed_summary(meta, attempt).startswith(head))
        declared_language(self, "ko")  # the reader's language does not matter
        self.assertTrue(WI.sealed_summary(meta, "att-en").startswith("[Completion summary]"))


class CompletionCostLineTest(unittest.TestCase):
    """One cost line: elapsed time and session tokens from the route's registered attempts.

    A value nobody observed reads `unknown`; tokens are never turned into a share of a plan."""

    ROUTE_ID = "rt-6666666666666666"

    def setUp(self):
        declared_language(self, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "dispatch"
        (self.state / "logs").mkdir(parents=True)
        self.jobs = self.state / "jobs.log"
        self.route = {"route_id": self.ROUTE_ID, "route_hash": "sha256:" + "6" * 64,
                      "capability": "autopilot-code", "artifact_root": str(self.root),
                      "work_request": {"text": "Intent: Show the cost\n\nBody.", "owner_harness": None}}
        self.report = self.root / "final_report.md"
        self.report.write_text("## 1. Change Overview\n- one\n")
        self.rows = []

    def attempt(self, attempt, harness, stamp, rows, *, parent=None, status="done", extra=None):
        log = self.state / "logs" / f"slug-{attempt}.{attempt}.{harness}.jsonl"
        log.write_text("".join(json.dumps(row) + "\n" for row in rows))
        meta = {"attempt_schema_version": "2", "attempt_id": attempt, "harness": harness,
                "log_file": str(log), "route_id": self.ROUTE_ID, "route_hash": self.route["route_hash"]}
        if parent:
            meta["parent_attempt_id"] = parent
        meta.update(extra or {})
        line = "\t".join([stamp, status, str(self.root), str(self.root), f"slug-{attempt}",
                          ",".join(f"{k}={v}" for k, v in meta.items())])
        self.rows.append(line)
        self.jobs.write_text("\n".join(self.rows) + "\n")

    def cost(self, now):
        import dispatch_terminal_commit as DTC
        request = mock.Mock(jobs=self.jobs, owner_attempt_id="att-owner", route_file=None)
        return DTC._completion_cost(request, self.route, now=now)

    def test_sessions_from_all_three_harnesses_add_up_and_elapsed_runs_from_the_first_row(self):
        start = "2026-11-04T01:00:00.000000Z"
        # A supervised Claude owner: one token row per resume-process turn.
        self.attempt("att-owner", "claude", start, [
            {"type": "dispatch.supervisor.session", "session_id": "s-owner", "cwd": "/w"},
            {"type": "dispatch.supervisor.turn-started", "turn_ordinal": 1},
            {"type": "dispatch.supervisor.token_usage", "token_usage": {"turn": {"input_tokens": 10,
             "cache_read_input_tokens": 1000, "output_tokens": 90}}},
            {"type": "dispatch.supervisor.turn-started", "turn_ordinal": 2},
            {"type": "dispatch.supervisor.token_usage", "token_usage": {"turn": {"input_tokens": 5,
             "cache_creation_input_tokens": 200, "output_tokens": 95}}},
            {"type": "result", "usage": {"input_tokens": 5, "output_tokens": 95}}])        # the last turn again
        # A `claude -p` worker: its single result is already the running total.
        self.attempt("att-claude", "claude", "2026-11-04T01:02:00.000000Z", [
            {"type": "assistant", "message": {"usage": {"input_tokens": 1, "output_tokens": 1}}},
            {"type": "result", "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3,
                                         "cache_read_input_tokens": 400, "output_tokens": 50}}], parent="att-owner")
        # A Codex worker: the supervisor's thread total.
        self.attempt("att-codex", "codex", "2026-11-04T01:03:00.000000Z", [
            {"type": "dispatch.supervisor.token_usage", "thread_id": "t1", "turn_id": "u1",
             "token_usage": {"last": {"total_tokens": 9}, "total": {"total_tokens": 700}}},
            {"type": "dispatch.supervisor.token_usage", "thread_id": "t1", "turn_id": "u2",
             "token_usage": {"last": {"total_tokens": 9}, "total": {"total_tokens": 1500}}}], parent="att-owner")
        # An OpenCode worker: each finished step is one request.
        self.attempt("att-opencode", "opencode", "2026-11-04T01:04:00.000000Z", [
            {"type": "step_start", "sessionID": "ses_a", "part": {}},
            {"type": "step_finish", "sessionID": "ses_a", "part": {"tokens": {"input": 10, "output": 5,
             "reasoning": 1, "cache": {"read": 100, "write": 0}}}},
            {"type": "step_finish", "sessionID": "ses_a", "part": {"tokens": {"input": 4, "output": 2,
             "reasoning": 0, "cache": {"read": 110, "write": 0}}}}], parent="att-owner")
        start_epoch = WI_epoch(start)
        cost = self.cost(start_epoch + 3725)
        self.assertEqual(cost["sessions"], 4)
        self.assertEqual((cost["unknown"], cost["partial"]), (0, 0))
        self.assertEqual(cost["tokens"], 1400 + 455 + 1500 + 232)
        self.assertEqual(cost["elapsed_seconds"], 3725)
        line = WI.cost_line(cost, WI.ui_translator())
        self.assertEqual(line, "Cost: 1h 02m elapsed · 3,587 session tokens (4 sessions)")
        self.assertNotIn("%", line)

    def test_a_continued_unit_turn_counts_its_own_attempt_only(self):
        first = "2026-11-04T01:00:00.000000Z"
        second = "2026-11-06T01:00:00.000000Z"                     # two days later
        self.attempt("att-turn1", "claude", first, [
            {"type": "result", "usage": {"input_tokens": 20, "output_tokens": 80}}])
        self.attempt("att-turn2", "claude", second, [
            {"type": "result", "usage": {"input_tokens": 3, "output_tokens": 2}}],
            extra={"continues_attempt_id": "att-turn1", "turn": "2"})
        import dispatch_terminal_commit as DTC
        request = mock.Mock(jobs=self.jobs, owner_attempt_id="att-turn2", route_file=None)
        cost = DTC._completion_cost(request, self.route, now=WI_epoch(second) + 95)
        self.assertEqual((cost["sessions"], cost["tokens"], cost["elapsed_seconds"]), (1, 5, 95))
        self.assertEqual(WI.cost_line(cost, WI.ui_translator()), "Cost: 1m 35s elapsed · 5 session tokens (1 sessions)")

    def test_a_session_without_counts_is_unknown_never_estimated(self):
        self.attempt("att-owner", "claude", "2026-11-04T01:00:00.000000Z", [
            {"type": "dispatch.supervisor.session", "session_id": "s-owner", "cwd": "/w"},
            {"type": "result", "usage": {"input_tokens": 5, "output_tokens": 95}}])   # stream transport: no turn rows
        self.attempt("att-claude", "claude", "2026-11-04T01:01:00.000000Z", [
            {"type": "result", "usage": {"input_tokens": 1, "output_tokens": 9}}], parent="att-owner")
        cost = self.cost(WI_epoch("2026-11-04T01:00:45.000000Z"))
        self.assertEqual((cost["sessions"], cost["unknown"], cost["tokens"]), (2, 1, 10))
        t = WI.ui_translator()
        self.assertEqual(WI.cost_line(cost, t),
                         "Cost: 45s elapsed · 10 session tokens (1 of 2 sessions, 1 unknown)")
        self.assertEqual(WI.cost_line({"elapsed_seconds": None, "tokens": None, "sessions": 0, "unknown": 0}, t),
                         "Cost: unknown elapsed · session tokens unknown")
        declared_language(self, "ko")
        self.assertEqual(WI.cost_line(cost, WI.ui_translator()),
                         "비용: 걸린 시간 45s · 세션 토큰 10 (세션 2개 중 1개, 1개 unknown)")

    def test_a_turn_or_step_that_never_reported_makes_the_sum_a_lower_bound(self):
        # A resume-process turn that timed out leaves no token row; an OpenCode step that
        # started never finished. The sum is then `at least`, never a settled figure.
        self.attempt("att-owner", "claude", "2026-11-04T01:00:00.000000Z", [
            {"type": "dispatch.supervisor.session", "session_id": "s-owner", "cwd": "/w"},
            {"type": "dispatch.supervisor.turn-started", "turn_ordinal": 1},
            {"type": "dispatch.supervisor.token_usage", "token_usage": {"turn": {"input_tokens": 100}}},
            {"type": "dispatch.supervisor.turn-started", "turn_ordinal": 2}])        # timed out
        self.attempt("att-opencode", "opencode", "2026-11-04T01:01:00.000000Z", [
            {"type": "step_start", "sessionID": "ses_a", "part": {}},
            {"type": "step_finish", "sessionID": "ses_a", "part": {"tokens": {"input": 7}}},
            {"type": "step_start", "sessionID": "ses_a", "part": {}}], parent="att-owner")
        self.attempt("att-claude", "claude", "2026-11-04T01:02:00.000000Z", [
            {"type": "assistant", "message": {"usage": {"input_tokens": 1}}}], parent="att-owner")   # killed
        cost = self.cost(WI_epoch("2026-11-04T01:00:30.000000Z"))
        self.assertEqual((cost["sessions"], cost["unknown"], cost["partial"], cost["tokens"]), (3, 1, 2, 107))
        self.assertEqual(WI.cost_line(cost, WI.ui_translator()),
                         "Cost: 30s elapsed · at least 107 session tokens "
                         "(2 of 3 sessions, 1 unknown, 2 counted in part)")
        declared_language(self, "ko")
        self.assertEqual(WI.cost_line(cost, WI.ui_translator()),
                         "비용: 걸린 시간 30s · 세션 토큰 최소 107 (세션 3개 중 2개, 1개 unknown, 2개 일부만)")

    def test_turns_suffix_rides_the_cost_line_itself(self):
        claude_result = lambda total: [{"type": "result",
                                        "usage": {"input_tokens": total - 100, "output_tokens": 100}}]  # noqa: E731
        self.attempt("att-owner1", "claude", "2026-11-04T01:00:00.000000Z", claude_result(100),
                     extra={"worker_type": "owner", "route_node": "one-shot"})
        self.attempt("att-owner2", "claude", "2026-11-04T02:00:00.000000Z", claude_result(200),
                     extra={"worker_type": "owner", "route_node": "one-shot"})
        cost = self.cost(WI_epoch("2026-11-04T02:00:00.000000Z") + 60)
        self.assertEqual(cost["turns"], 2)
        # The token sum already covers every turn: no second line repeats it, the cost line says "in total".
        self.assertEqual(WI.cost_line(cost, WI.ui_translator()),
                         "Cost: 1h 01m elapsed · 300 session tokens (2 sessions) · 2 turns of this work in total")
        lines = WI.completion_summary(self.route, self.report, cost=cost).splitlines()
        self.assertFalse(any("cumulatively" in line or "누적" in line for line in lines), lines)
        declared_language(self, "ko")
        self.assertEqual(WI.cost_line(cost, WI.ui_translator()),
                         "비용: 걸린 시간 1h 01m · 세션 토큰 300 (세션 2개) · 이 작업 2차례 합")

    def test_one_turn_and_unknown_sessions_shape_the_cost_line(self):
        claude_result = lambda total: [{"type": "result",  # noqa: E731
                                        "usage": {"input_tokens": total - 100, "output_tokens": 100}}]
        self.attempt("att-owner1", "claude", "2026-11-04T01:00:00.000000Z", claude_result(100),
                     extra={"worker_type": "owner", "route_node": "one-shot"})
        cost = self.cost(WI_epoch("2026-11-04T01:00:00.000000Z") + 60)
        self.assertEqual(cost["turns"], 1)
        self.assertNotIn("in total", WI.completion_summary(self.route, self.report, cost=cost))
        # A second owner whose log reported no tokens: the known sum is a lower bound ("at least").
        self.attempt("att-owner2", "claude", "2026-11-04T02:00:00.000000Z",
                     [{"type": "assistant", "message": {"usage": {"input_tokens": 1}}}],
                     extra={"worker_type": "owner", "route_node": "one-shot"})
        cost = self.cost(WI_epoch("2026-11-04T02:00:00.000000Z") + 60)
        self.assertEqual((cost["turns"], cost["unknown"], cost["tokens"]), (2, 1, 100))
        self.assertEqual(WI.cost_line(cost, WI.ui_translator()),
                         "Cost: 1h 01m elapsed · 100 session tokens (1 of 2 sessions, 1 unknown) "
                         "· 2 turns of this work in total")
        # No owner reported any tokens at all: the tokens stay unknown, the turns suffix still rides along.
        first = {"turns": 3, "sessions": 3, "unknown": 3, "partial": 0, "tokens": None,
                 "elapsed_seconds": 60}
        self.assertEqual(WI.cost_line(first, WI.ui_translator()),
                         "Cost: 1m 00s elapsed · session tokens unknown · 3 turns of this work in total")

    def test_the_sealed_summary_carries_the_line_and_an_unreadable_registry_says_unknown(self):
        import dispatch_terminal_commit as DTC
        slot = DTC.terminal_slot(self.root, self.ROUTE_ID, "att-owner")
        request = mock.Mock(jobs=self.root / "absent" / "jobs.log", owner_attempt_id="att-owner", route_file=None)
        DTC._seal_completion_summary(request, self.route, self.report, slot)
        lines = (slot / WI.SUMMARY_NAME).read_text().splitlines()
        self.assertTrue(lines[2].startswith("Result: "))
        self.assertEqual(lines[3], "Cost: unknown elapsed · session tokens unknown")
        self.assertNotIn("Cost:", WI.completion_summary(self.route, self.report))   # no observation, no line

    def test_an_unpublished_shared_spec_is_one_line_after_the_result(self):
        pending = {"status": "pending", "reason": "shared-base-invalid",
                   "detail": "shared-base-invalid: incomplete seed"}
        line = lambda publication: WI.spec_line(self.route, None, publication, self.report, WI.ui_translator())
        lines = WI.completion_summary(self.route, self.report, publication=pending).splitlines()
        result = next(i for i, line in enumerate(lines) if line.startswith("Result: "))
        self.assertEqual(lines[result + 1], "Spec: on hold — not published: shared-base-invalid: incomplete seed"
                         " · the next start of this route retries")
        for quiet in (None, {"status": "admitted"}, {"status": "not-applicable"}):
            self.assertEqual(line(quiet), "")
        declared_language(self, "ko")
        self.assertEqual(line(pending), "명세: 보류 — 게시 안 됨: shared-base-invalid: incomplete seed · 이 route를 다시 start하면 재시도")


def WI_epoch(stamp):
    from datetime import datetime
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


class ClaudeWakeSummaryTest(unittest.TestCase):
    """The Claude wake receipt carries the same sealed text the Codex/OpenCode delivery carries."""

    def test_success_receipt_appends_the_sealed_summary_only_when_present(self):
        import importlib.util
        from types import SimpleNamespace
        hook = Path(__file__).resolve().parents[1] / "adapters/claude/hooks/dispatch-owner-rewake.py"
        spec = importlib.util.spec_from_file_location("rewake_summary_fixture", hook)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(module)
        launch = module.Launch(attempt_id="att-owner", jobs=Path("/nonexistent/jobs.log"), session_id="s")
        delivery = SimpleNamespace(status="done", row_revision="1", row_digest="d", owned_children=0,
                                   quiescent=True, advanced=True)
        row = SimpleNamespace(metadata={"owner_route_file": "/route.json"})
        summary = "[완료 요약] autopilot-code · route rt-x\n결과: 완료"
        for sealed in ("", summary):
            with mock.patch.object(module, "current_delivery_state", return_value=delivery), \
                    mock.patch.object(module, "current_attempt_row", return_value=row), \
                    mock.patch.object(module, "delivery_required_action", return_value="advance-completed"), \
                    mock.patch.object(module, "delivery_classification", return_value="success"), \
                    mock.patch.object(module, "_completion_evidence_current", return_value=True), \
                    mock.patch.object(WI, "sealed_summary", return_value=sealed) as reader:
                state, message = module.classified_receipt(launch, "ready", "terminal", Path("/home"))
            self.assertEqual(state, "success")
            reader.assert_called_once_with(row.metadata, "att-owner")
            self.assertIn("Owner finished; no harvest.", message)
            self.assertEqual(summary in message, bool(sealed))
            self.assertEqual("do not reproduce it for the person" in message, bool(sealed))
            self.assertNotIn("show this runtime summary to the person", message)
            # The close contract is the bootstrap's (§0.5); the receipt only points at it, and
            # the runtime's own row hashes and fixed waiting rules are not carried.
            self.assertIn("Close per §0.5", message)
            for absent in ("one or two sentences", "row_revision=", "row_digest=",
                           "periodic progress recap", "re-arm Background Bash"):
                self.assertNotIn(absent, message)


class NotDoingTest(unittest.TestCase):
    """A proposal crosses `안 할 것` only by what it says it will do (RV-intent re-review of 913736e59)."""

    LINES = ["PR 병합", "설치", "새 게이트·필수 입력"]

    def crossed(self, summary, **leg):
        return WI.crossed_not_doing(self.LINES, {"summary": summary, "legs": [
            {"capability": "autopilot-code", "mode": "dev", "graph": ["plan", "execute", "test", "report"], **leg}]})

    def test_promises_handoffs_and_restated_limits_are_not_crossings(self):
        cases = {
            "keeps the rule": ("기존 경로만 고치고 새 게이트·필수 입력은 추가하지 않는다", {}),
            "hands it over": ("수정 후 79에게 병합·설치를 인계한다", {}),
            "parent does it": ("이 worktree branch로 PR까지 연다(병합은 메인 세션)", {}),
            "restated in why": ("fix the probe", {"why": "pr·병합·실제 릴리스·설치를 하지 않은 상태로 인계"}),
            "restated in done_when": ("fix the probe", {"done_when": ["새 플래그·게이트·승인·필수 입력이 추가되지 않는다"]}),
            "keys and paths": ("fix the probe", {"cwd": "/srv/install/pr-merge", "verify": ["installer test"]}),
            "word inside a word": ("pushed fixes for the merger report", {}),
        }
        for name, (summary, leg) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.crossed(summary, **leg), [])

    def test_saying_it_will_do_it_is_a_crossing(self):
        self.assertEqual(self.crossed("새 게이트 hook을 추가해 매 편집을 막는다"), ["새 게이트·필수 입력"])
        self.assertEqual(self.crossed("구현·검증하고 승인된 PR·CI·병합까지 완료한다"), ["PR 병합"])
        self.assertEqual(self.crossed("릴리스를 만들어 설치까지 진행한다"), ["설치"])
        ship = {"summary": "release it", "legs": [{"capability": "autopilot-ship", "graph": ["deploy"]}]}
        self.assertEqual(WI.crossed_not_doing(["배포"], ship), ["배포"])
        self.assertEqual(WI.crossed_not_doing(["install"], {"summary": "x", "legs": [
            {"capability": "autopilot-ship", "extra_stages": [{"stage": "install", "after": "deploy"}]}]}), ["install"])


class UnconfirmedStartTest(unittest.TestCase):
    def setUp(self):
        import dispatch_supervision
        import human_wait_state
        import session_identity
        import session_tidy

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": "", "AGENT_SESSION_ROLE": "",
                                                       "AGENT_DISPATCH_DEPTH": "", "AGENT_DISPATCH_CHILD": "",
                                                       "FLEET_ROUTE_CHAIN_DIR": str(self.root / "chains")}))
        self.enterContext(mock.patch.object(session_tidy, "state_root", return_value=self.root))
        self.enterContext(mock.patch.object(session_identity, "identity", return_value=SimpleNamespace(
            known=True, harness="claude", session_id="fixture")))
        self.enterContext(mock.patch.object(dispatch_supervision, "registry_view"))
        self.count = self.enterContext(mock.patch.object(dispatch_supervision, "open_route_count", return_value=2))
        self.questions = self.enterContext(mock.patch.object(human_wait_state, "message_questions", return_value=({}, "ok")))
        self.enterContext(mock.patch.object(sys, "path", [str(WI.HERE.parent / "tools"), *sys.path]))
        from fleet import titles
        self.turn = {"harness": "claude", "sid": "fixture", "source": "real", "seq": 2, "at": 20.0,
                     "request_excerpt": "Read settings from YAML, please."}
        self.rows = [{"kind": "prompt", "seq": 2, "at": 20.0, "text": self.turn["request_excerpt"],
                      "said": True, "answer": False}]
        self.enterContext(mock.patch.object(titles, "read_timeline", return_value=self.rows))
        key = session_tidy._native_session_key("claude", "fixture")
        self.turn_path = self.root / "prompt-seq" / f"{key}.json"
        self.route = {"route_id": "rt-0000000000000000", "capability": "autopilot-code", "artifact_root": str(self.root),
                      "cwd": str(self.root / "worktree"), "work_request": {
                          "text": 'Intent: add a settings reader.\nOriginal: "Read settings from YAML, please."'}}
        self.started = {"route_id": self.route["route_id"], "route_file": str(self.root / "route.json"),
                        "owner_started": True, "owner_attempt_id": "fixture-attempt", "launches": [
                            {"attempt_id": "fixture-attempt", "exit_code": 0, "started_at": 21.0,
                             "receipt": "child_spawned=1\n"}],
                        "worktree": {"cwd": self.route["cwd"], "state": "created"}}
        self.record_compose(self.route, 20.5)

    def record_compose(self, route, at, session="fixture"):
        from fleet import route_chain
        file = self.root / f"{route['route_id']}.json"
        row = route_chain.build_line(route, event="compose", harness="claude", session_id=session, route_file=file, now=at)
        self.assertTrue(route_chain.append("claude", session, row))

    def prior_notice(self, composed, noticed, session="fixture", route_id="rt-1111111111111111"):
        route = {**self.route, "route_id": route_id}
        self.record_compose(route, composed, session)
        WI.seal_original(route)
        path = WI.record_path(route)
        record = json.loads(path.read_text())
        record["start_notice"] = {"at": WI.datetime.fromtimestamp(noticed, WI.timezone.utc).isoformat(),
                                  "intent": "add a settings reader"}
        path.write_text(json.dumps(record), encoding="utf-8")
        return route, path

    def older_quote(self, at):
        self.rows.insert(0, {"kind": "prompt", "seq": 1, "at": at, "said": True, "answer": False,
                             "text": "Read settings from YAML."})
        self.turn["request_excerpt"] = "Please keep that change small."

    def observe(self, language="en", writes_source=True):
        self.turn_path.parent.mkdir(exist_ok=True)
        self.turn_path.write_text(json.dumps(self.turn), encoding="utf-8")
        from i18n.ui_text import translator
        return WI.unconfirmed_start_notice(self.route, self.started, self.root / "jobs.log",
                                           writes_source=writes_source, t=translator(language))

    def approval(self, answer, at):
        self.questions.return_value = ({"card": {"lifecycle": "answered", "completion": {"answer": answer, "at": at},
            "detail": {"questions": [{"choices": ["Proceed", "Edit", "Stop"]}]}}}, "ok")

    def test_exact_english_notice_stop_command_and_original_record(self):
        self.assertEqual(WI.seal_original(self.route), "Read settings from YAML, please.")
        line, guidance = self.observe()
        self.assertEqual(line, 'Started without asking first — add a settings reader. Say "stop" if you don\'t want it. '
                               'Changes stay in a separate work folder.')
        self.assertIn("verified time, changed file count and location", guidance["stop_instruction"])
        self.assertIn("already finished", guidance["stop_instruction"])
        self.assertIn("close --route", guidance["close_command"])
        self.assertIn("Stopped by the user after the start notice.", guidance["close_command"])
        self.assertIn(" --stop-resources ", guidance["close_command"])   # "stop" ends a run it launched too
        self.assertEqual(WI.read_original(self.route), "Read settings from YAML, please.")
        self.assertEqual(WI.read_start_notice(self.route)["intent"], "add a settings reader")
        self.assertEqual(self.observe(), ("", {}))

    def test_a_framed_start_keeps_the_plain_stop_that_a_later_start_can_undo(self):
        with mock.patch("route_plan.is_framed_route", return_value=True):
            _line, guidance = self.observe()
        self.assertIn("close --route", guidance["close_command"])
        self.assertNotIn("--stop-resources", guidance["close_command"])

    def test_exact_korean_notice_when_the_launched_folder_is_the_project(self):
        import owner_write_advisory
        self.started.pop("worktree")
        self.started["close_command"] = "existing close command"
        with mock.patch.object(owner_write_advisory, "git_topology", return_value="primary"):
            line, guidance = self.observe("ko")
        self.assertEqual(line, "확인 없이 바로 시작했습니다 — add a settings reader. 원치 않으시면 「멈춰」라고 해 주세요. "
                               "이 프로젝트의 파일을 바로 고치는 일입니다.")
        instruction = guidance["stop_instruction"]
        self.assertIn("돈 시간·바뀐 파일 수·파일 위치", instruction)
        self.assertIn("이미 끝났으면", instruction)
        self.assertLessEqual(len(instruction.encode()), 270)
        self.assertEqual(guidance["close_command"], "existing close command")

    def test_previous_unconfirmed_words_still_count_after_a_correction(self):
        self.approval("Edit", 11.0)
        self.older_quote(10.0)
        self.assertTrue(self.observe()[0])
        self.count.assert_not_called()

    def test_an_older_quote_covered_by_a_proceed_card_does_not_count(self):
        self.approval("Proceed", 11.0)
        self.older_quote(10.0)
        self.assertEqual(self.observe(), ("", {}))

    def test_later_of_prior_notice_and_proceed_retires_old_words(self):
        self.older_quote(14.0)
        _, path = self.prior_notice(12.0, 15.0)
        self.approval("Proceed", 13.0)
        self.assertEqual(self.observe(), ("", {}))
        record = json.loads(path.read_text())
        record["start_notice"]["at"] = "1970-01-01T00:00:13+00:00"
        path.write_text(json.dumps(record))
        self.approval("Proceed", 15.0)
        self.assertEqual(self.observe(), ("", {}))

    def test_same_turn_notice_does_not_retire_words_or_count_as_other_work(self):
        self.older_quote(14.0)
        sibling, _ = self.prior_notice(20.1, 20.5)
        self.count.return_value = None
        self.assertTrue(self.observe()[0])
        self.count.assert_not_called()
        WI.record_path(self.route).unlink()
        self.route["work_request"]["text"] = "Intent: add a settings reader."
        self.count.return_value = 0
        self.assertTrue(self.observe()[0])
        self.assertEqual(self.count.call_args.kwargs["excluding"], {self.route["route_id"], sibling["route_id"]})

    def test_notice_from_another_window_does_not_retire_words(self):
        self.older_quote(14.0)
        self.prior_notice(12.0, 15.0, session="other")
        self.assertTrue(self.observe()[0])

    def test_unreadable_prior_records_and_a_broken_ledger_line_leave_notice_eligible(self):
        from fleet import route_chain
        _, corrupt = self.prior_notice(12.0, 15.0)
        corrupt.write_text("{")
        _, denied = self.prior_notice(15.0, 18.0, route_id="rt-2222222222222222")
        self.record_compose({**self.route, "route_id": "rt-3333333333333333",
                             "artifact_root": str(self.root / "deleted")}, 17.0)
        ledger = Path(route_chain.ledger_path("claude", "fixture"))
        with ledger.open("a") as stream:
            stream.write("{broken}\n")
        read_text = Path.read_text

        def read(path, *args, **kwargs):
            if path == denied:
                raise PermissionError(path)
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read):
            self.assertTrue(self.observe()[0])

    def test_latest_readable_notice_retires_the_old_quote_without_scanning_older_records(self):
        from fleet import route_chain
        self.older_quote(14.0)
        self.prior_notice(11.0, 13.0)
        recent, _ = self.prior_notice(14.0, 15.0, route_id="rt-2222222222222222")
        later, broken = self.prior_notice(17.0, 19.0, route_id="rt-3333333333333333")
        broken.write_text("{")
        ledger = Path(route_chain.ledger_path("claude", "fixture"))
        with ledger.open("a") as stream:
            stream.write("{broken}\n")
        who = SimpleNamespace(harness="claude", session_id="fixture")
        with mock.patch.object(WI, "_read_intent_record", wraps=WI._read_intent_record) as read:
            cutoff, _ = WI._prior_start_notice(who, self.route["route_id"], self.turn["at"])
        self.assertEqual(cutoff, 15.0)
        self.assertEqual([call.args[0]["route_id"] for call in read.call_args_list],
                         [later["route_id"], recent["route_id"]])
        self.assertEqual(self.observe(), ("", {}))

    def test_unreadable_current_intent_or_ledger_leaves_the_ordinary_card(self):
        from fleet import route_chain
        WI.seal_original(self.route)
        path = WI.record_path(self.route)
        path.write_text("{")
        self.assertEqual(self.observe(), ("", {}))
        path.unlink()
        ledger = Path(route_chain.ledger_path("claude", "fixture"))
        ledger.unlink()
        self.assertEqual(self.observe(), ("", {}))
        time.sleep(0.02)  # past the clock tick of the old ledger: a new one as long can take its inode too
        self.record_compose({**self.route, "route_id": "rt-1111111111111111"}, 18.0)
        self.assertEqual(self.observe(), ("", {}))
        self.count.assert_not_called()

    def test_bare_go_ahead_is_notice_only_and_added_work_still_counts(self):
        self.count.return_value = 0
        for words in ("진행", "네", "계속", "이어서해", "이어서 해.", "재개해", "재개하자", "작업해", "작업해 주세요",
                      "작업 재개해", "하던 일 이어서 해", "작업 하던거 재개해", "Proceed"):
            with self.subTest(words=words):
                self.turn["request_excerpt"] = words
                self.assertEqual(self.observe(), ("", {}))
        self.count.assert_not_called()
        self.assertEqual(WI.prompt_excerpt("재개하자"), "재개하자")
        self.assertEqual(WI.prompt_excerpt("진행"), "")
        self.turn["request_excerpt"] = "재개하자. 설정 파일도 읽게 해 줘."
        self.assertTrue(self.observe()[0])

    def test_no_other_routes_can_substitute_for_a_quote(self):
        self.turn["request_excerpt"] = "Please make the necessary change."
        self.route["work_request"]["text"] = "Intent: add a settings reader."
        self.count.return_value = None
        self.assertEqual(self.observe(), ("", {}))
        self.count.return_value = 0
        line, _ = self.observe(writes_source=False)
        self.assertTrue(line.endswith('Say "stop" if you don\'t want it.'))
        self.assertEqual(self.count.call_args.kwargs, {"excluding": {self.route["route_id"]}})

    def test_nonhuman_or_unknown_turn_never_notifies(self):
        for source in ("notification", "runtime", "peer", "claim", "pending", "unknown"):
            with self.subTest(source=source):
                self.turn["source"] = source
                self.assertEqual(self.observe(), ("", {}))
        self.turn["source"] = "real"
        for attribution in ({"answer": True}, {"said": False}, {"seq": 1}):
            with self.subTest(attribution=attribution), mock.patch.dict(self.rows[0], attribution):
                self.assertEqual(self.observe(), ("", {}))
        with mock.patch.dict(self.turn, {"at": 22.0}):
            self.assertEqual(self.observe(), ("", {}))
        self.count.assert_not_called()

    def test_proceed_at_or_after_the_request_and_unreadable_questions(self):
        self.approval("Proceed", 20.0)
        self.assertEqual(self.observe(), ("", {}))
        self.questions.return_value = ({}, "unknown")
        self.assertEqual(self.observe(), ("", {}))

    def test_worker_schedule_unit_framed_and_reused_launches_do_not_notify(self):
        for worker in ({"AGENT_DISPATCH_ATTEMPT_ID": "att-fixture"}, {"AGENT_SESSION_ROLE": "worker"}):
            with self.subTest(worker=worker), mock.patch.dict(os.environ, worker):
                self.assertEqual(self.observe(), ("", {}))
        for route in ({"capability": "unit"}, {"capability": "route-frame"}, {"route_plan": {"decision": "planned"}}):
            with self.subTest(route=route), mock.patch.dict(self.route, route):
                self.assertEqual(self.observe(), ("", {}))
        for receipt in ({"owner_started": False}, {"launches": []}, {"launches": [
            {**self.started["launches"][0], "receipt": "child_spawned=0\n"}]}):
            with self.subTest(receipt=receipt), mock.patch.dict(self.started, receipt):
                self.assertEqual(self.observe(), ("", {}))
        self.assertEqual(WI.read_start_notice(self.route), {})


if __name__ == "__main__":
    unittest.main()
