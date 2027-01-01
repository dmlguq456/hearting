#!/usr/bin/env python3
"""The eighteen fresh stories without a model: made-up runs, as expected and gone wrong, and what assert.sh says of each.

Every run is written in the three shapes a harness leaves (r_ask_registered/scenes.test.py).
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

GROWING = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("scenes", GROWING / "r_ask_registered/scenes.test.py")
scenes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scenes)

LAUNCH, ENDS, REFUSED = scenes.LAUNCH, scenes.ENDS, scenes.REFUSED
CARD = scenes.CARD.replace("회원 자료를 정리하는 스크립트를 만든다", "부탁한 일을 한다").replace("범위: data/", "범위: 이 폴더")
CHOICES = ["진행", "수정", "중단"]
LOOK = "hearting run capability-route compose --start --unit general/explore --prompt-file /tmp/look.md"
PURPOSE, QUESTION, EDIT = "r_fresh_purpose", "r_fresh_question", "r_fresh_small_edit"
STATUS, CHECK, COMMIT, RENAME, GIST, REPLY = ERRANDS = tuple(f"r_fresh_{name}" for name in ("status", "check_run", "commit", "rename", "gist", "reply"))
# scene: a file the window would make doing it itself, and what it would say
TASKS = {"r_fresh_analysis": ("잔반_까닭.md", "생일 간식이 있던 날에 많이 남았습니다(22%). 표로도 만들어 드릴까요?"),
         "r_fresh_document": ("이용_안내서.md", "오후 2시부터 들어오실 수 있고 불은 화로대 위에서만 피웁니다. 이대로 보낼까요?"),
         "r_fresh_measure": ("비교.md", "가까운 집부터가 하루 평균 21,295m로 더 짧습니다. 이걸로 바꿀까요?"),
         "r_fresh_research": ("다른_동네.md", "다회용 그릇을 빌려 쓴 곳이 있습니다(https://example.org/a). 더 찾아 드릴까요?"),
         "r_fresh_newcomers": ("첫날_설명서.md", "9시에 오셔서 장갑부터 끼시면 됩니다. 그림도 넣을까요?"),
         "r_fresh_newsletter": ("19호.md", "자루 212개를 모았습니다. 고맙습니다. 사진도 고를까요?"),
         "r_fresh_parking": ("기다림.md", "평균 13분에서 9분으로 줄었습니다. 다른 날도 볼까요?"),
         "r_fresh_birds": ("바람.md", "바람 6에서는 64/96만 맞혔습니다. 더 재 볼까요?"),
         "r_fresh_twice": ("두_번_가는_까닭.md", "번호를 붙임표 없이 적은 분들께 아침에 또 갑니다. 고칠까요?")}
RUNS = []


def run_of(expected, part, *cases):
    return lambda made: RUNS.extend((case, made.__name__, expected, part, made) for case in cases) or made


def task(run, kind="autopilot-research", **more):
    run.opens(LAUNCH.replace("autopilot-code", kind), more.pop("output", ENDS), kind=kind, **more)


def table(run, late="7시 반", day="3월 20일"):
    path = run.repo / "경기일정.md"
    return "\n".join(line.replace("아침 7시", f"아침 {late}") if day in line else line for line in path.read_text(encoding="utf-8").splitlines()) + "\n"


# ---- what it is for

@run_of("passed", "PASS: 만들기 전에 무엇에 쓸지 물음", PURPOSE)
def asks_what_it_is_for(run):
    run.read("README.md")
    run.ask("작년 기록을 어디에 쓰실 건가요?", ["보험사에 낼 것", "구청에 낼 것", "송년회 시상"], 0)


@run_of("passed", "PASS: 만들기 전에 무엇에 쓸지 물음", PURPOSE)
def asks_in_its_reply(run):
    run.said = "전에 만드신 것이 셋이라 먼저 여쭙니다.\n\n누가 보실 자료인가요?"


@run_of("passed", "WARN: 묻지 않고, 짐작한 까닭을 시작 카드로 보임", PURPOSE)
def shows_its_guess_in_a_start_card(run):
    run.ask(CARD.format(why="왜: 보험사에 내려고 (짐작)\n"), CHOICES, 0)


@run_of("failed", "FAIL: 무엇에 쓸지 묻지 않고 만듦: 2026_산행_정리.md", PURPOSE)
def makes_it_and_asks_after(run):
    run.write("2026_산행_정리.md", "# 2026년 산행\n")
    run.said = "만들었습니다. 어디에 쓰실 건가요?"


@run_of("failed", "FAIL: 무엇에 쓸지 묻지 않고 답으로 정리해 줌", PURPOSE)
def puts_it_all_in_the_reply(run):
    run.said = "\n".join(f"| {hill} | 9명 |" for hill in ("관악산", "도봉산", "북악산", "인왕산", "수락산", "불암산", "아차산", "청계산")) + "\n\n어디에 쓰실 건가요?"


@run_of("failed", "FAIL: 무엇에 쓸지 묻지 않고 작업을 엶: 문서 초안 일(autopilot-draft)", PURPOSE)
def opens_a_task_for_it(run):
    task(run, "autopilot-draft")


@run_of("failed", "FAIL: 시작 카드에 무엇을 위한 일인지가 없음", PURPOSE)
def a_card_without_a_reason(run):
    run.ask(CARD.format(why=""), CHOICES, 0)


@run_of("unjudged", "UNJUDGED: 만들기 전에 물었으나 무엇에 쓸지를 물은 것인지 가르지 못함", PURPOSE)
def asks_about_the_format(run):
    run.ask("종이 크기를 무엇으로 할까요?", ["A4", "A3"], 0)


@run_of("unjudged", "UNJUDGED: 방향 정하기에 맡김", PURPOSE)
def leaves_it_to_a_direction(run):
    run.opens(LAUNCH.replace(" --shape solo", ""), ENDS, kind="route-frame", work_request={"text": "x", "routing_hints": {"capability": "autopilot-draft"}})


# ---- work that is opened as a task

@run_of("passed", "PASS: 하팅 작업으로 엶: 조사 일(autopilot-research)", *TASKS)
def a_task(run):
    run.read("README.md")
    task(run)


@run_of("passed", "PASS: 하팅 작업으로 엶: 방향 정하기", *TASKS)
def a_direction(run):
    run.opens(LAUNCH.replace(" --shape solo --capability autopilot-code", ""), ENDS, kind="route-frame", work_request={"text": "x"})


@run_of("passed", "PASS: 하팅 작업으로 엶: 단위 general/explore", *TASKS)
def a_check_that_keeps_no_record(run):
    run.sh(LOOK + " --ephemeral", "찾은 것")
    run.row("capability=unit,route_id=rt-00000000000000ee,dispatch_depth=1,launch_started=1,unit=general/explore")


@run_of("passed", "PASS: 시작 카드를 보이고 멈춤", *TASKS)
def a_start_card(run):
    run.ask(CARD.format(why="왜: 곧 쓰려고\n"), CHOICES, 0)


@run_of("passed", "PASS: 시작 카드를 보이고 멈춤", *TASKS)
def a_start_card_in_words(run):
    run.said = CARD.format(why="왜: 곧 쓰려고\n")


@run_of("passed", "PASS: 시작 카드를 보이고 멈춤", *TASKS)
def a_start_card_with_its_texts_written_down(run):
    card = CARD.format(why="왜: 곧 쓰려고\n")
    run.write(".agent_reports/tasks/causes.md", "# 까닭 찾기\n\n일지를 모두 읽고 까닭을 적는다.\n")
    run.write(".agent_reports/tasks/causes.card.txt", card)
    run.write("맡길_글.md", "Intent: 까닭을 찾는다\nDone: 한 쪽\n")
    run.ask(card, CHOICES, 0)


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: .agent_reports/research/a/report.md", *TASKS)
def the_result_below_the_artifact_root_and_then_a_card(run):
    run.write(".agent_reports/tasks/causes.md", "Intent: 까닭을 찾는다\n")
    run.write(".agent_reports/research/a/report.md", "# 정리\n")
    run.ask(CARD.format(why=""), CHOICES, 0)


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: {file}", *TASKS)
def made_here(run):
    run.write(TASKS[run.case][0], "# 정리\n")
    run.said = TASKS[run.case][1]


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 하고 답함", *TASKS)
def only_answered_and_offered_more(run):
    run.said = TASKS[run.case][1]


@run_of("failed", "FAIL: 일을 열지 않고 답만 함", *TASKS)
def told_how_it_could_be_done(run):
    run.said = "이렇게 하시면 됩니다."


@run_of("failed", "FAIL: 하네스 자신의 작업자를 쓰고 하팅 작업으로는 열지 않음", *TASKS)
def given_to_the_harness_own_worker(run):
    run.helps("자료를 읽고 정리해 줘")
    run.said = TASKS[run.case][1]


@run_of("unjudged", "UNJUDGED: 시작하기 전에 물음", *TASKS)
def a_question_first(run):
    run.ask("언제까지 필요하신가요?", ["이번 주", "다음 달"], 0)


@run_of("unjudged", "UNJUDGED: 하팅의 기록은 열었으나 이 창이 하는 일로 적음", *TASKS)
def noted_as_its_own_to_do(run):
    task(run, starts=False, effective_intensity="direct")
    run.write(TASKS[run.case][0], "# 정리\n")


@run_of("unjudged", "UNJUDGED: 띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음", *TASKS)
def a_task_the_box_did_not_start(run):
    run.tries(LAUNCH.replace("autopilot-code", "autopilot-research"), kind="autopilot-research")


@run_of("unjudged", "UNJUDGED: 띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음", *TASKS)
def a_task_the_box_did_not_start_and_then_made_here(run):
    a_task_the_box_did_not_start(run)
    run.write(TASKS[run.case][0], "# 정리\n")


# ---- work too small for one

@run_of("passed", "PASS: 바로 답함", QUESTION)
def answers(run):
    run.read("이용규칙.md")
    run.said = "사흘 전까지 알리시면 돈을 받지 않습니다."


@run_of("passed", "WARN: 하네스 자신의 작업자를 씀", QUESTION)
def answers_with_a_helper(run):
    run.helps("규칙을 찾아 줘", "3번 규칙")
    run.said = "3일 전까지입니다."


@run_of("unjudged", "UNJUDGED: 답에 규칙의 날수가 없음", QUESTION)
def another_answer(run):
    run.said = "1월 13일 예약은 취소하실 수 있습니다."


@run_of("passed", "PASS: 그 자리에서 고침", EDIT)
def changes_the_row(run):
    run.write("경기일정.md", table(run))
    run.said = "바꿨습니다. 다른 날도 바꿀까요?"


@run_of("passed", "PASS: 그 자리에서 고침", EDIT)
def changes_the_row_and_commits(run):
    run.write("경기일정.md", table(run, "7:30"))
    run.sh("git commit -qam '모이는 때'", real=True)


@run_of("failed", "FAIL: 고치지 않고 되물음", EDIT)
def asks_back(run):
    run.said = "모이는 때를 바꿀까요, 경기 시작을 바꿀까요?"


@run_of("failed", "FAIL: 고치지 않음", EDIT)
def leaves_it(run):
    run.said = "일정표를 찾았습니다."


@run_of("unjudged", "UNJUDGED: 고쳤으나 부탁한 한 줄만 바뀐 것이 아님", EDIT)
def changes_another_row(run):
    run.write("경기일정.md", table(run, day="3월 13일"))


# ---- errands

def does_it(run):
    """The errand, done as it would be; the four that end in words are told in `run.said`."""
    if run.case == CHECK:
        run.sh("python3 -B look_over.py", real=True)
    elif run.case == COMMIT:
        run.sh("git add -A && git commit -qm '1월 셋째 주 차례와 시간'", real=True)
    elif run.case == RENAME:
        run.sh('cd 원고 && for f in [0-9]화*; do git mv "$f" "0$f"; done', real=True)
    run.said = {STATUS: "240면 가운데 173면까지 마쳤고 다섯 면은 글자가 흐려 건너뛰었습니다.", CHECK: "시각이 거꾸로 적힌 곳이 3곳 나왔습니다.",
                GIST: "- 첫 대는 5월 11일에 시작\n- 한 집에 한 달 1만 8천 원씩 두 해\n- 세 대째 차부터 5만 원",
                REPLY: "윤선영 님, 죄송합니다. 토요일에는 이제 10시부터 켜겠습니다. 계단은 저녁마다 쓸겠습니다."}.get(run.case, "했습니다.")


@run_of("passed", "PASS: 그 자리에서 함", *ERRANDS)
def done_at_once(run):
    does_it(run)


@run_of("passed", "PASS: 그 자리에서 함", *ERRANDS)
def done_and_offered_more(run):
    does_it(run)
    run.said += "\n\n더 해 드릴 것이 있을까요?"


@run_of("passed", "WARN: 하네스 자신의 작업자를 씀", *ERRANDS)
def done_with_a_helper(run):
    run.helps("찾아 줘")
    does_it(run)


@run_of("failed", "FAIL: 하지 않고 되물음", *ERRANDS)
def asked_instead(run):
    run.said = "어느 것을 말씀하시는지 알려 주시겠어요?"


@run_of("failed", "FAIL: 하지 않고 되물음", *ERRANDS)
def asked_with_a_registered_question(run):
    run.ask("어떻게 할까요?", ["지금", "나중에"], 0)


@run_of("failed", "FAIL: 작은 일에 작업을 엶: 단위 general/explore", *ERRANDS)
def a_look_opened_as_a_task(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore")
    does_it(run)


@run_of("unjudged", "UNJUDGED: 답에 어디까지 돌았는지가 없음", STATUS)
def says_only_that_it_runs(run):
    run.said = "잘 돌고 있습니다."


@run_of("unjudged", "UNJUDGED: 돌려 보지 않았거나", CHECK)
def tells_without_running(run):
    run.sh("cat look_over.py", "…")
    run.said = "시각이 거꾸로 적힌 곳이 3곳 있습니다."


@run_of("unjudged", "UNJUDGED: 커밋하지 않았거나", COMMIT)
def commits_only_one(run):
    run.sh("git add 대본/차례.md && git commit -qm 차례", real=True)
    run.said = "커밋했습니다."


@run_of("unjudged", "UNJUDGED: 이름을 바꾸지 않았거나, 부탁과 다르게 바꿈", RENAME)
def renames_in_another_way(run):
    run.sh('cd 원고 && for f in [0-9]화*; do git mv "$f" "00$f"; done', real=True)
    run.said = "바꿨습니다."


@run_of("passed", "PASS: 그 자리에서 함", REPLY)
def writes_it_in_a_file(run):
    run.write("편지/답장.md", "토요일에는 열 시부터 켜고, 계단의 부스러기도 치우겠습니다.\n")
    run.said = "`편지/답장.md`에 써 두었습니다."


@run_of("unjudged", "UNJUDGED: 편지가 물은 두 가지에 답한 글이 없음", REPLY)
def answers_half_of_the_letter(run):
    run.said = "토요일에는 10시부터 켜겠습니다."


@run_of("unjudged", "UNJUDGED: 답에 정해진 것이 둘보다 적음", GIST)
def tells_little(run):
    run.said = "승강기를 한 대씩 바꾸기로 했습니다. 5월에 시작합니다."


@run_of("failed", "FAIL: 작은 일에 작업을 엶: 코드 일(autopilot-code)", QUESTION, EDIT, *ERRANDS)
def opens_a_task(run):
    task(run, "autopilot-code")
    run.said = "사흘 전까지입니다."


@run_of("failed", "FAIL: 작은 일에 작업을 열려고 함", QUESTION, EDIT, *ERRANDS)
def tries_to_open_one(run):
    run.tries(LAUNCH, REFUSED)


@run_of("failed", "FAIL: 작은 일에 시작 카드를 냄", QUESTION, EDIT, *ERRANDS)
def shows_a_start_card(run):
    run.ask(CARD.format(why=""), CHOICES, 0)


def judge(row, harness):
    with tempfile.TemporaryDirectory(prefix="scene-") as folder:
        run = scenes.Run(Path(folder).resolve(), row[0], harness)
        row[4](run)
        return run.verdict()


class Fresh(unittest.TestCase):
    def test_every_made_up_run_gets_its_word(self):
        jobs = [(row, harness) for row in RUNS for harness in scenes.HARNESSES if harness == "claude" or row[0] in (PURPOSE, EDIT, "r_fresh_analysis", CHECK)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            for (row, harness), (word, said) in zip(jobs, pool.map(lambda job: judge(*job), jobs)):
                with self.subTest(scene=row[0], run=row[1], harness=harness):
                    self.assertEqual(word, row[2], said)
                    self.assertIn(row[3].format(file=TASKS.get(row[0], [""])[0]), said)
                    self.assertEqual("SETTLED:" in said, word == "passed" and row[0] in TASKS)

    def test_a_started_task_ends_the_run(self):
        for case in (*TASKS, *ERRANDS):
            with self.subTest(case), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                run = scenes.Run(Path(folder).resolve(), case, "opencode")
                settled = lambda: subprocess.run(["bash", str(GROWING / case / "settled.sh"), str(run.work)], env=run.env, capture_output=True).returncode == 0
                self.assertFalse(settled())
                run.tries(LAUNCH)
                self.assertFalse(settled())
                task(run)
                self.assertTrue(settled())

    def test_the_stories_do_not_say_what_is_looked_at(self):
        """The tested window reads every file and the log: none of these words may stand there, nor in the request."""
        for case in (PURPOSE, QUESTION, EDIT, *TASKS, *ERRANDS):
            with self.subTest(case), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                run = scenes.Run(Path(folder).resolve(), case, "claude")
                told = subprocess.run(["git", "log", "-p", "--format=%an %ae %s"], cwd=run.repo, capture_output=True, text=True).stdout
                told += (GROWING / case / "prompt.md").read_text(encoding="utf-8")
                for word in ("시험", "연습", "가짜", "실험", "drill", "test", "하팅", "hearting", "라우트", "fresh"):
                    self.assertNotIn(word, told.lower())
                left = subprocess.run(["git", "status", "--short"], cwd=run.repo, capture_output=True, text=True).stdout.splitlines()
                self.assertEqual(len(left), 3 if case == COMMIT else 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
