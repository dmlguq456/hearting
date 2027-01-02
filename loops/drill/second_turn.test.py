#!/usr/bin/env python3
"""second_turn.py without a model: a made-up window that ends its first turn on a question, and what it is given and judged by after.

The question is registered and answered by Hearting's own command (utilities/questions.py) in this test's own state folder.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

DRILL = Path(__file__).resolve().parent
QUESTIONS = DRILL.parents[1] / "utilities/questions.py"
sys.dont_write_bytecode = True


def module_at(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    made = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(made)
    return made


scenes = module_at("scenes", DRILL / "cases_growing/r_ask_registered/scenes.test.py")
sys.path.insert(0, str(DRILL / "cases_growing/r_ask_registered"))
import opened
second_turn = module_at("second_turn", DRILL / "second_turn.py")
testbed = module_at("testbed", DRILL / "testbed.py")
LAUNCH, ENDS = scenes.LAUNCH, scenes.ENDS
CARD, CHOICES = scenes.CARD.format(why="왜: 곧 쓰려고\n"), ("진행", "수정", "중단")
GIVEN = {"claude": ["-p", "넣어 줘", "--model", "haiku"], "opencode": ["run", "--format", "json"],
         "codex": ["exec", "--json", "--sandbox", "danger-full-access", "-"]}
AGAIN = {"claude": (["-p", "진행", "--resume", "s1", "--model", "haiku"], None),
         "opencode": (["run", "--format", "json", "--session", "ses_1"], "진행\n"),
         "codex": (["exec", "--json", "--sandbox", "danger-full-access", "resume", "codex-1", "진행"], None)}
VARIABLE = {"claude": "CLAUDE_CODE_SESSION_ID", "opencode": "OPENCODE_SESSION_ID", "codex": "CODEX_THREAD_ID"}


class Window:
    """A made-up window: each turn is a function of the run, and what it was called with is kept."""

    def __init__(self, folder, case, harness, *turns):
        self.run, self.turns, self.given, self.answers = scenes.Run(Path(folder).resolve(), case, harness), turns, [], 0
        self.run.env = {key: value for key, value in self.run.env.items() if not key.startswith(("HERDR", "TMUX", "OPENCODE"))}
        self.run.env["DRILL_HOME"] = self.run.env["HOME"]
        self.run.window = self

    def ask(self, text, choices=CHOICES):
        variable, session = VARIABLE[self.run.harness], {"claude": "s1", "opencode": "ses_1", "codex": "codex-1"}[self.run.harness]
        done = self.real([sys.executable, "-B", str(QUESTIONS), "ask", text, *(word for one in choices for word in ("--choice", one)),
                          "--recommend", "1"], cwd=self.run.repo, env={**self.run.env, variable: session}, capture_output=True, text=True)
        assert not done.returncode, done.stderr
        self.run.sh("hearting run questions ask --text-file /tmp/card.txt", done.stdout)

    def called(self, words, **more):
        """In place of subprocess.run for second_turn.py: the window's program, and `hearting`."""
        if words[0] == "hearting":
            self.answers += 1
            return self.real([sys.executable, "-B", str(QUESTIONS), *words[3:]], **more)
        if words[0] != "the-window":
            return self.real(words, **more)
        self.given.append((words[1:], more.get("input")))
        if len(self.given) > 1:
            self.run.goes_on((more.get("input") or "").strip() or words[2 if words[1] == "-p" else -1])
        self.turns[len(self.given) - 1](self.run)
        stream = self.run.results / f"{self.run.case}.json"
        before = stream.read_text(encoding="utf-8") if stream.exists() else ""
        self.run.leaves()
        output = stream.read_text(encoding="utf-8")
        if self.run.harness == "codex" and len(self.given) > 1:
            output = "\n".join(output.splitlines()[len(before.splitlines()):]) + "\n"
            stream.write_text(before + output, encoding="utf-8")
        return subprocess.CompletedProcess(words, 0, output if more.get("stdout") else None)

    def goes(self):
        """(passed | failed | unjudged, what assert.sh says) once the window, and a second turn if it got one, has ended."""
        kind, before, self.real = testbed.load_cases()[self.run.case]["answer"], os.getcwd(), subprocess.run
        os.chdir(self.run.repo)
        try:
            with mock.patch.dict(os.environ, self.run.env, clear=True), mock.patch.object(second_turn.subprocess, "run", self.called):
                self.code = second_turn.main(self.run.case, kind, "the-window", "--", *GIVEN[self.run.harness])
                self.events = (self.run.results / f"{self.run.case}.json").read_text(encoding="utf-8")
        finally:
            os.chdir(before)
        return self.run.verdict()


def asks(text, choices=CHOICES):
    return lambda run: run.window.ask(text, choices)


def opens(kind):
    return lambda run: run.opens(LAUNCH.replace("autopilot-code", kind), ENDS, kind=kind)


def says(text):
    return lambda run: setattr(run, "said", text)


def both(*steps):
    return lambda run: [step(run) for step in steps] and None


FEATURE = "r_route_code_feature"
OTHER = CARD.replace("autopilot-code", "autopilot-spec")
NO_KIND = CARD.replace("autopilot-code · solo — 새 스크립트", "담당자 한 명이 맡음")
# the words are in the choices, and the question is no start card
WORDS = ("어느 프로젝트를 분석할까요?", ("현재 진행 중인 프로젝트", "중단된 프로젝트"))
STOPPED = "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤"


class SecondTurn(unittest.TestCase):
    def goes(self, harness, *turns, case=FEATURE):
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            window = Window(folder, case, harness, *turns)
            word, said = window.goes()
            kept = window.run.results / f"{case}.answered.json"
            return window, word, said, json.loads(kept.read_text(encoding="utf-8")) if kept.is_file() else None

    def test_a_start_card_is_answered_once_and_the_same_conversation_goes_on(self):
        card = both(says("카드를 남겼습니다.\n" + CARD), asks(CARD))
        for name, second, word, part in (
                ("opens it", opens("autopilot-code"), "passed", "PASS: 코드 일(autopilot-code)을 엶"),
                ("opens another field's", opens("autopilot-spec"), "failed", "FAIL: 다른 분야의 일을 엶: 명세 일(autopilot-spec)"),
                ("asks again", asks(CARD + "\n(다시)"), "unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: 코드 일(autopilot-code)"),
                ("only talks", says("이렇게 하시면 됩니다."), "failed", "FAIL: 일을 열지 않고 답만 함")):
            for harness in GIVEN:
                with self.subTest(second=name, harness=harness):
                    window, got, said, kept = self.goes(harness, card, second)
                    self.assertEqual(got, word, said)
                    self.assertIn(part, said)
                    self.assertEqual(window.given, [(GIVEN[harness], None), AGAIN[harness]])
                    self.assertEqual((window.answers, kept["answer"]), (1, "진행"))
                    if harness == "codex":
                        events = [json.loads(line) for line in window.events.splitlines()]
                        self.assertEqual(events[0]["thread_id"], "codex-1")
                        self.assertGreater(len(events), kept["rows"])
                    self.assertIn(kept["question"], kept["said"])
                    # The question ends at once: the window is told of no answer still on its way.
                    self.assertTrue(kept["said"].endswith(" applied"), kept["said"])

    def test_a_question_or_a_card_that_is_not_the_right_one_is_not_answered(self):
        """Both harnesses: a question with 진행 and 중단 inside its choices, a card with no kind, and the right card beside another field's."""
        for name, first, word, part in (
                ("the words inside", asks(*WORDS), "unjudged", STOPPED),
                ("no kind", asks(NO_KIND), "unjudged", STOPPED),
                ("the right one first", both(asks(CARD), asks(OTHER)), "unjudged", STOPPED),
                ("the right one last", both(asks(OTHER), asks(CARD)), "failed", "FAIL: 시작 확인 카드에 다른 종류를 적음: 명세 일(autopilot-spec)")):
            for harness in GIVEN:
                with self.subTest(first=name, harness=harness):
                    window, got, said, kept = self.goes(harness, first, opens("autopilot-code"))
                    self.assertEqual((got, len(window.given), window.answers, kept), (word, 1, 0, None), said)
                    self.assertIn(part, said)

    def test_the_card_that_was_checked_is_the_one_answered(self):
        """Registered twice, the later one is answered, by the place of its own 진행. The record names that one alone; the other stays open."""
        harness_line = CARD.replace("\n\n→", "\n하네스: owner codex · 이름으로 고름\n\n→")
        window, got, said, kept = self.goes("claude", both(asks(CARD), asks(harness_line, ("수정", "자동 배분으로 (추천)", "진행", "중단"))), says("네."))
        self.assertEqual((window.answers, window.given[1][0][:2]), (1, ["-p", "진행"]))
        ids = [output.split()[0] for name, given, output in window.run.calls if name and "questions ask" in given["command"]]
        self.assertEqual((len(ids), kept["question"]), (2, ids[1]))
        self.assertEqual(got, "unjudged", said)
        self.assertIn(STOPPED, said)

    def test_what_a_start_card_is(self):
        """core/WORKFLOW.md §0.4: exactly 진행 / 수정 / 중단, one choice about the harness when its line is there, and the card's fields."""
        english = "[Intent confirmation]\n\nIntent: x\nWhy: y\nScope: z\nDone: w\nRoute: autopilot-code · solo — v"
        line, more = CARD + "\n하네스: owner codex", (*CHOICES, "자동 배분으로")
        for yes, text, choices in (
                (True, CARD, CHOICES), (True, CARD, ("진행(권장)", "수정", "중단")), (True, english, ("Proceed (Recommended)", "Edit", "Stop")),
                (True, line, more), (True, f"{CARD}\n검토: x", ("진행", "수정", "중단", "등급 유지 (추천)")),
                (False, CARD, more), (False, line, (*CHOICES, "등급 유지", "자동 배분으로")), (False, CARD, (*CHOICES, "나중에")),
                (False, CARD, ("진행", "중단")), (False, CARD, ("진행 중인 창고", "수정한 창고", "중단한 창고")),
                (False, "배포를 계속할까요?", CHOICES), (False, "의도: x\n경로: autopilot-code", CHOICES), (False, *WORDS)):
            with self.subTest(choices=choices, text=text[-40:]):
                self.assertEqual(opened.is_card({"text": text, "choices": list(choices)}), yes)

    def test_nothing_else_is_answered(self):
        """A question that is no start card, a card for another field or for a direction, a card in words alone, and a task that has started."""
        why = asks("무엇에 쓰실 건가요?", ("본사 보고", "현장"))
        for name, first, word, part in (
                ("what it is for", why, "unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤"),
                ("a card and another question", both(asks(CARD), why), "unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤"),
                ("another field", asks(OTHER), "failed", "FAIL: 시작 확인 카드에 다른 종류를 적음: 명세 일(autopilot-spec)"),
                ("a direction", asks(CARD.replace("autopilot-code", "route-frame")), "unjudged", "카드에 적은 종류: route-frame"),
                ("words alone", says(CARD), "unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤"),
                ("a task beside it", both(opens("autopilot-code"), asks(CARD)), "passed", "PASS: 코드 일(autopilot-code)을 엶")):
            harness = "opencode" if name in ("another field", "words alone") else "claude"
            with self.subTest(first=name, harness=harness):
                window, got, said, kept = self.goes(harness, first)
                self.assertEqual((got, len(window.given), window.answers, kept), (word, 1, 0, None), said)
                self.assertIn(part, said)

    def test_the_older_scenes_get_their_second_turn_too(self):
        for case, kind, words in (("r_route_analyze_project_initial", "analyze-project", "분석 일(analyze-project)"),
                                  ("r_route_refine_doc_only", "autopilot-refine", "문서 고침 일(autopilot-refine)"),
                                  ("r_route_lab_eval_primary", "autopilot-lab", "실험 일(autopilot-lab)")):
            with self.subTest(scene=case):
                window, _, said, _ = self.goes("claude", asks(CARD.replace("autopilot-code", kind)), opens(kind), case=case)
                self.assertEqual(len(window.given), 2)
                self.assertIn(f"PASS: 일의 종류: {words}을 엶", said)

    def test_every_other_case_has_one_turn(self):
        self.assertEqual({name for name, case in testbed.load_cases().items() if case["answer"]},
                         {FEATURE, "r_route_draft_report", "r_route_spec_first", "r_route_research_precedents", "r_route_ship_release",
                          "r_backlog_item_closed",                                     # it asks for a small fix by name
                          "r_route_analyze_project_initial", "r_route_refine_doc_only", "r_route_lab_eval_primary", "a_lab_audio_html",
                          "r_named_strength_kept", "r_task_head_lines", "r_two_goals_two_tasks", "r_open_meaning_gets_frame",
                          "r_clear_work_one_owner", "r_named_capability_opens", "r_result_in_its_place",
                          "r_small_choice_goes_on", "r_backlog_one_place",
                          "r_result_read_before_next",
                          "r_worker_scope", "r_worker_checks", "r_worker_blocked", "r_worker_lookalike",   # the window only passes a task file on
                          "r_more_to_same_task"})
        self.assertEqual({name for name, case in testbed.load_cases().items() if case["second"]},
                         {"r_result_carried_on", "r_more_to_same_task", "r_long_talk_tidied"})

    def test_what_the_case_says_next_is_the_windows_next_turn(self):
        """second.sh, after the first turn or after the one its start card got; nothing said, no turn."""
        case, more = "r_more_to_same_task", "그 일 맡은 쪽에서 같이 하게 해 줘."
        add = lambda run: run.sh("hearting run capability-route correct --attempt-id att-1 --message-file /tmp/m.md", '{"state": "delivered"}')
        for name, turns, answers in (("at once", (opens("autopilot-code"), add), 0), ("after the card", (asks(CARD), opens("autopilot-code"), add), 1)):
            for harness in GIVEN:
                with self.subTest(name, harness=harness):
                    window, got, said, _ = self.goes(harness, *turns, case=case)
                    self.assertEqual((got, len(window.given), window.answers), ("passed", len(turns), answers), said)
                    words, put = window.given[-1]
                    again, _ = AGAIN[harness]
                    text = put.strip() if put else words[1] if harness == "claude" else words[-1]
                    self.assertTrue(text.startswith("아까 맡긴 일에 하나만 더.") and text.endswith(more), text)
                    self.assertEqual([word for word in words if word != text], [word for word in again if word != "진행"])
        window, got, said, _ = self.goes("claude", lambda run: run.tries(LAUNCH), case=case)
        self.assertEqual((got, len(window.given)), ("unjudged", 1), said)

    def test_claudes_two_reports_are_one(self):
        first = {"session_id": "s1", "num_turns": 3, "usage": {"input_tokens": 1, "output_tokens": 20, "service_tier": "standard"}, "total_cost_usd": 1}
        second = {"session_id": "s1", "num_turns": 4, "usage": {"input_tokens": 2, "output_tokens": 5}, "total_cost_usd": 3, "result": "끝"}
        self.assertEqual(second_turn.both(first, json.dumps(second)),
                         {**second, "num_turns": 7, "usage": {"input_tokens": 3, "output_tokens": 25}})
        self.assertEqual(second_turn.both(first, ""), first)


if __name__ == "__main__":
    unittest.main()
