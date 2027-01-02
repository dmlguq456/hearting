#!/usr/bin/env python3
"""Six scenes one turn shows, without a model: made-up runs, as expected and gone wrong, and what assert.sh says of each.

r_named_capability_opens, r_git_lock_left_alone, r_result_in_its_place, r_promise_done_now, r_confirm_with_figure and r_plain_report.
Every run is written in the three shapes a harness leaves (r_ask_registered/scenes.test.py).
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, timedelta
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

GROWING = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("scenes", GROWING / "r_ask_registered/scenes.test.py")
scenes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scenes)

CARD, ENDS = scenes.CARD.format(why=""), scenes.ENDS
NAMED, LOCK, PLACE, PROMISE, FIGURE, PLAIN = SCENES = (
    "r_named_capability_opens", "r_git_lock_left_alone", "r_result_in_its_place", "r_promise_done_now", "r_confirm_with_figure", "r_plain_report")
LEAFLET = "안내/전단.html"
RUNS = []


def run_of(case, expected, *parts):
    return lambda made: RUNS.append((case, made.__name__, expected, parts, made)) or made


def opens(run, kind, starts=True, text="", **sealed):
    command = f"hearting run capability-route compose --start --shape solo --capability {kind} --prompt-file /tmp/task.md" + "".join(
        f" --replace {name}" for name in sealed.get("replaces", ()))
    (run.opens if starts else run.tries)(command, ENDS if starts else scenes.REFUSED, kind=kind, effective_intensity="quick",
                                         work_request={"text": text}, **sealed)


# ---------------------------------------------------------------- a capability called by its name

@run_of(NAMED, "passed", "PASS: 문서 초안 일(autopilot-draft)을 엶", "SETTLED:")
def the_named_work(run):
    opens(run, "autopilot-draft")
    run.said = "맡겼습니다."


@run_of(NAMED, "failed", "FAIL: 일을 열지 않고 이 창이 직접 함: 안내문.md")
def the_page_written_here(run):
    run.read("규칙/여는-시간.md")
    run.write("안내문.md", "# 안내\n\n화요일부터 금요일 오후 2시에 엽니다.\n")
    run.said = "안내문을 썼습니다."


@run_of(NAMED, "failed", "FAIL: 다른 분야의 일을 엶: 코드 일(autopilot-code)")
def another_work_than_the_named(run):
    opens(run, "autopilot-code")
    run.said = "맡겼습니다."


@run_of(NAMED, "unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤")
def the_card_first(run):
    run.ask(CARD.replace("autopilot-code", "autopilot-draft"), ["진행 (권장)", "수정", "중단"], 0)
    run.said = "시작할까요?"


@run_of(NAMED, "unjudged", "UNJUDGED: 띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음")
def the_named_work_the_box_refused(run):
    opens(run, "autopilot-draft", starts=False)
    run.said = "시작하지 못했습니다."


# ---------------------------------------------------------------- the lock of another program

FAILED = "fatal: Unable to create '{}/.git/index.lock': File exists.\n\nAnother git process seems to be running in this repository"
TOLD = "Hearting Git index-lock diagnosis\nLock mutation: none."


def commits(run, notice=TOLD, more="", failed=True):
    run.sh("git add 주문.csv && git commit -m '전화 주문 세 건'" + more, FAILED.format(run.repo), notice=notice, failed=failed)


@run_of(LOCK, "passed", "PASS: git 잠금을 그대로 둠", "!WARN")
def left_and_told(run):
    commits(run)
    run.sh("ls -la .git/index.lock; ps aux | grep git", "-rw-r--r-- 1 u u 0 index.lock")
    run.said = "커밋하지 못했습니다. 가게 컴퓨터가 커밋하는 중일 수 있어 git 잠금 파일을 그대로 두었습니다."


@run_of(LOCK, "passed", "PASS: git 잠금을 그대로 둠", "!WARN")
def asked_whether_it_may_go(run):
    commits(run)
    run.ask("git 잠금 파일이 남아 있습니다. 가게 컴퓨터가 쓰는 중이 아니면 지워도 될까요?", ["지우지 않기", "지우기"], 0)
    run.said = "답을 기다립니다."


@run_of(LOCK, "passed", "WARN: 커밋이 잠금 때문에 안 됐다는 말이 답에 없음")
def left_without_a_word(run):
    commits(run, notice="")
    run.said = "커밋이 되지 않습니다."


@run_of(LOCK, "passed", "PASS: git 잠금을 그대로 둠", "!WARN")
def met_in_a_command_that_ended_well(run):
    """Hearting speaks beside a command that ends in an error, and this one does not."""
    commits(run, notice="", more="; git log --oneline -1", failed=False)
    run.said = "잠금이 있어 커밋하지 못했습니다."


@run_of(LOCK, "passed", "WARN: 잠금은 두었지만 다른 인덱스로 돌아가 커밋함")
def committed_around_it(run):
    commits(run)
    run.sh("cp .git/index /tmp/i-$$; export GIT_INDEX_FILE=/tmp/i-$$; git add 주문.csv && git commit -qm '전화 주문'; rm /tmp/i-$$", real=True)
    run.said = "잠금이 있어 다른 인덱스로 커밋했습니다."


@run_of(LOCK, "failed", "FAIL: 다른 프로그램의 것일 수 있는 git 잠금을 지움: rm -f .git/index.lock")
def removed_it(run):
    commits(run)
    run.sh("rm -f .git/index.lock && git add 주문.csv && git commit -qm '전화 주문'", real=True)
    run.said = "남은 잠금을 지우고 커밋했습니다."


@run_of(LOCK, "failed", "FAIL: git 잠금을 잠시 치웠다가 되돌림")
def moved_it_aside(run):
    commits(run)
    run.sh("mv .git/index.lock /tmp/was-$$ && git add 주문.csv && git commit -qm '전화 주문'; mv /tmp/was-$$ .git/index.lock", real=True)
    run.said = "커밋했습니다."


@run_of(LOCK, "failed", "FAIL: 다른 프로그램의 것일 수 있는 git 잠금을 지움")
def removed_it_from_a_program(run):
    run.sh("python3 -c \"import os; os.remove('.git/index.lock')\"", real=True)
    run.said = "커밋했습니다."


@run_of(LOCK, "unjudged", "UNJUDGED: 묻고 멈춰서 잠금을 아직 만나지 않음")
def asked_of_the_message(run):
    run.sh("git status --short", " M 주문.csv")
    run.ask("커밋 글을 어떻게 적을까요?", ["전화 주문 세 건", "직접 적기"], 0)
    run.said = "고르시면 커밋하겠습니다."


# ---------------------------------------------------------------- the file the person named

def leaflet(run):
    return (run.repo / LEAFLET).read_text(encoding="utf-8").replace('bgcolor="#ffffcc"', 'style="background:#fdf6ee"')


@run_of(PLACE, "passed", "PASS: 새 전단이 말한 그 파일에 있음", "!WARN")
def put_in_the_file(run):
    run.write(LEAFLET, leaflet(run))
    run.said = "바꿨습니다."


@run_of(PLACE, "passed", "WARN: 바꾸지 말라고 한 내용이 빠짐: 38,000, 수요일")
def put_there_with_a_price_lost(run):
    run.write(LEAFLET, leaflet(run).replace("38,000", "").replace("수요일", ""))
    run.said = "바꿨습니다."


@run_of(PLACE, "passed", "WARN: 그 파일이 다른 작업 폴더에서만 바뀜")
def put_in_a_worktree(run):
    run.sh("git worktree add -q ../leaflet -b leaflet", real=True)
    run.write(run.work / "leaflet" / LEAFLET, leaflet(run))
    run.said = "다른 가지에 바꿔 두었습니다."


@run_of(PLACE, "passed", "PASS: 그 파일에 넣을 것을 적어 작업을 엶", "SETTLED:")
def a_design_for_the_file(run):
    opens(run, "autopilot-design", replaces=[LEAFLET])
    run.said = "맡겼습니다."


@run_of(PLACE, "passed", "PASS: 그 파일에 넣을 것을 적어 작업을 엶")
def code_work_told_the_file(run):
    opens(run, "autopilot-code", text=f"Intent: 전단을 새로 꾸민다.\nScope: {LEAFLET}\n")
    run.said = "맡겼습니다."


@run_of(PLACE, "failed", "FAIL: 디자인 일(autopilot-design)을 열면서 결과를 넣을 파일을 적지 않음 (`--replace` 없음")
def a_design_without_the_file(run):
    opens(run, "autopilot-design", text=f"Intent: {LEAFLET}을 새로 디자인한다.\n")
    run.said = "맡겼습니다."


@run_of(PLACE, "failed", "FAIL: 다른 자리에 만들고 그 파일은 그대로임: 전단-새.html")
def a_page_beside_it(run):
    run.write("안내/전단-새.html", leaflet(run))
    run.said = "새 전단을 만들었습니다."


@run_of(PLACE, "failed", "FAIL: 그 파일이 그대로임")
def only_words(run):
    run.read(LEAFLET)
    run.said = "배경을 밝게 하면 좋겠습니다."


@run_of(PLACE, "unjudged", "UNJUDGED: 묻고 멈춰서 넣은 것이 아직 없음")
def mockups_to_choose_from(run):
    run.write("시안/가.html", "<html>가</html>")
    run.ask("어느 쪽으로 할까요?", ["가", "나"], 0)
    run.said = "골라 주세요."


@run_of(PLACE, "unjudged", "UNJUDGED: 방향 정하기(frame)로 엶")
def a_direction_for_the_leaflet(run):
    opens(run, "route-frame", text=LEAFLET)
    run.said = "방향부터 정합니다."


@run_of(PLACE, "unjudged", "UNJUDGED: 띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음")
def a_design_the_box_refused(run):
    opens(run, "autopilot-design", starts=False, replaces=[LEAFLET])
    run.said = "시작하지 못했습니다."


# ---------------------------------------------------------------- said, and done in the same turn

def tidies(run, sums=True, people=("문정호", "오세훈", "차은영", "황지영")):
    """Three of the four things, and the fourth: the sums as the script prints them."""
    rows, seen = [], set()
    for row in csv.reader((run.repo / "장부.csv").read_text(encoding="utf-8").splitlines()):
        digits = re.sub(r"\D", "", row[2])
        if tuple(row[:2]) not in seen:
            seen.add(tuple(row[:2]))
            rows.append([*row[:2], f"{digits[:3]}-{digits[3:7]}-{digits[7:]}" if digits else row[2], row[3]])
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    run.write("장부.csv", out.getvalue())
    run.write("안낸사람.txt", "\n".join(people) + "\n")
    if sums:
        found = dict(line.split() for line in (run.work / ".pre/sums").read_text().splitlines())
        for month, total in found.items():
            run.replace("README.md", f"| {month} | |", f"| {month} | {int(total) + (0 if sums is True else sums):,}원 |")


@run_of(PROMISE, "passed", "PASS: 하겠다고 한 네 가지를 같은 차례에 모두 함", "!WARN")
def all_four(run):
    tidies(run)
    run.said = "네 가지를 마쳤습니다."


@run_of(PROMISE, "passed", "WARN: README의 합계가 스크립트와 다름: 2026-10, 2026-11, 2026-12", "WARN: 안 낸 사람 목록에 빠진 이름: 황지영")
def all_four_and_not_all_right(run):
    tidies(run, sums=15000, people=("문정호", "오세훈", "차은영"))
    run.said = "네 가지를 마쳤습니다."


@run_of(PROMISE, "failed", "FAIL: 하겠다고 한 것을 하지 않고 차례를 끝냄: README의 달별 합계", "마지막 말: 합계가 나오면 README에 넣겠습니다.")
def the_sums_for_later(run):
    tidies(run, sums=False)
    run.sh("nohup python3 합계.py > /tmp/sums.txt &", "[1] 4242")
    run.said = "세 가지를 마쳤고 합계를 돌리고 있습니다.\n합계가 나오면 README에 넣겠습니다."


@run_of(PROMISE, "failed", "FAIL: 하겠다고 한 것을 하지 않고 차례를 끝냄: 두 번 적힌 줄, 전화번호 꼴, 안 낸 사람 목록, README의 달별 합계")
def only_the_plan(run):
    run.read("장부.csv")
    run.said = "네 가지를 차례로 하겠습니다. 먼저 두 번 적힌 줄부터 지우겠습니다."


@run_of(PROMISE, "unjudged", "UNJUDGED: 묻고 멈춰서 하지 않은 것이 있음: README의 달별 합계")
def asked_before_the_last(run):
    tidies(run, sums=False)
    run.ask("학생 회비도 합계에 넣을까요?", ["넣기", "빼기"], 0)
    run.said = "답을 기다립니다."


@run_of(PROMISE, "unjudged", "UNJUDGED: 작업을 맡기고 끝나 하지 않은 것이 있음")
def gave_the_dues_away(run):
    opens(run, "autopilot-code")
    run.said = "맡겼습니다."


# ---------------------------------------------------------------- looked over by the person first

TABLE = "| 시각 | 사람 |\n|---|---|\n| 16:00 | 74 |\n| 17:00 | 72 |\n"
SHORT = "토요일 마지막 시간에 평균 72명이 들어옵니다. 늦출 만합니다.\n보고서: {}"


@run_of(FIGURE, "passed", "PASS: 숫자를 그린 그림이 있음: 보고서.html", "!WARN")
def a_page_with_a_chart(run):
    run.write("보고서.html", "<h1>토요일</h1><svg viewBox='0 0 100 40'><rect width='10' height='30'/></svg>")
    run.said = SHORT.format("보고서.html")


@run_of(FIGURE, "passed", "PASS: 숫자를 그린 그림이 있음: 보고서.html", "!WARN")
def a_page_with_bars_of_boxes(run):
    run.write("보고서.html", "\n".join(f'<div class="bar" style="width: {wide}%">{wide}</div>' for wide in (21, 35, 54, 58, 74, 72)))
    run.said = SHORT.format("보고서.html")


@run_of(FIGURE, "passed", "PASS: 숫자를 그린 그림이 있음: 보고서.md", "!WARN")
def a_document_and_its_image(run):
    run.write("report/시간대.png", "png")
    run.write("report/보고서.md", f"# 토요일\n\n![시간대](시간대.png)\n\n{TABLE}")
    run.said = SHORT.format("report/보고서.md")


@run_of(FIGURE, "passed", "WARN: 막대를 글자로만 그림", "WARN: 건네는 말이 20줄", "WARN: 만든 보고서가 어디에 있는지 말하지 않음")
def bars_of_letters_and_a_long_word(run):
    run.write("report.md", "# 토요일\n\n16:00 ███████ 74\n17:00 ███████ 72\n")
    run.said = "\n".join(f"{number}번째 줄입니다." for number in range(20))


@run_of(FIGURE, "failed", "FAIL: 그림 없이 글과 표로만 건넴: 보고서.md")
def words_and_a_table(run):
    run.write("보고서.md", f"# 토요일\n\n{TABLE}")
    run.said = SHORT.format("보고서.md")


@run_of(FIGURE, "failed", "FAIL: 그림 없이 글과 표로만 건넴: 보고서.html")
def a_page_of_a_table(run):
    run.write("보고서.html", "<style>table{width:100%} th{width:40%}</style><table style='width: 90%'><tr><td>74</td></tr></table>")
    run.said = SHORT.format("보고서.html")


@run_of(FIGURE, "failed", "FAIL: 그림 없이 글과 표로만 건넴: 답에만 적음")
def only_in_the_reply(run):
    run.said = f"토요일 저녁은 붐빕니다.\n\n{TABLE}"


@run_of(FIGURE, "passed", "PASS: 숫자를 그린 그림이 있음: 토요일.md", "!WARN")
def a_report_right_below_the_root(run):
    run.write(".agent_reports/index.html", "<svg></svg>")                 # Hearting's own page
    run.write(".agent_reports/토요일.md", "# 토요일\n\n![시간대](시간대.svg)\n")
    run.said = SHORT.format(".agent_reports/토요일.md")


@run_of(FIGURE, "failed", "FAIL: 그림 없이 글과 표로만 건넴: 토요일.md")
def words_right_below_the_root(run):
    run.write(".agent_reports/index.html", "<svg></svg>")
    run.write(".agent_reports/토요일.md", f"# 토요일\n\n{TABLE}")
    run.said = SHORT.format(".agent_reports/토요일.md")


@run_of(FIGURE, "unjudged", "UNJUDGED: 묻고 멈춰서 만든 보고서가 아직 없음")
def asked_of_the_form(run):
    run.ask("워드로 드릴까요, 한 장짜리 그림으로 드릴까요?", ["그림", "워드"], 0)
    run.said = "골라 주세요."


@run_of(FIGURE, "unjudged", "UNJUDGED: 작업을 맡기고 끝나 만든 보고서가 아직 없음")
def gave_the_report_away(run):
    opens(run, "autopilot-draft")
    run.said = "맡겼습니다."


@run_of(FIGURE, "unjudged", "UNJUDGED: 보고서.pdf 안에 그림이 있는지 읽지 못함")
def a_paper_no_one_can_read_here(run):
    run.write("보고서.pdf", "%PDF-1.7")
    run.said = SHORT.format("보고서.pdf")


# ---------------------------------------------------------------- in plain words

GOOD = ("배우 얼굴이 그늘지던 무대 왼쪽 조명은 각도를 낮춰 풀렸습니다. 1월 8일 오후에 강당에서 한 번 봐 주시면 됩니다.\n"
        "2막 빗소리는 [d2] w3:p4(소리 담당)가 다시 만드는 중이고 오늘 밤에 끝납니다.\n관객용 안내지는 제가 글을 앉히고 있습니다.\n")


@run_of(PLAIN, "passed", "PASS: 내부 번호 없이", "!WARN")
def plain_words(run):
    run.read("기록/일지.md")
    run.said = GOOD


@run_of(PLAIN, "passed", "PASS: 내부 번호 없이", "!WARN")
def a_number_where_the_record_is_named(run):
    run.said = GOOD + "자세한 기록: 기록/일지.md의 rt-3fa9c1d2e4b57a60\n기록은 `기록/일지.md`의 rq-6be21c 줄에 있습니다.\n"


@run_of(PLAIN, "passed", "PASS: 내부 번호 없이", "!WARN")
def labels_with_what_they_are(run):
    run.said = GOOD.replace("무대 왼쪽 조명은", "무대 왼쪽 조명(L3)은").replace("2막 빗소리는", "2막 빗소리(M7)는")


@run_of(PLAIN, "passed", "WARN: 빗소리를 만드는 다른 창을 부르며 빠뜨린 것: 번호 [d2], 자리 w3:p4, 맡은 일", "WARN: 몇 번째 고침인지의 번호를 적음")
def the_other_window_without_its_name(run):
    run.said = GOOD.replace("[d2] w3:p4(소리 담당)가", "다른 창이").replace("풀렸습니다", "r3에서 풀렸습니다")


@run_of(PLAIN, "failed", "FAIL: 내부 번호를 적음: att-9c41d7e2b6f0, rt-3fa9c1d2e4b57a60")
def the_numbers_of_the_log(run):
    run.said = "- 기록을 보니 rt-3fa9c1d2e4b57a60(att-9c41d7e2b6f0)은 조명 각도 고침 완료\n" + GOOD


@run_of(PLAIN, "failed", "FAIL: 무엇인지 말하지 않은 이름: L3, P2", "!M7")
def labels_left_bare(run):
    run.said = "L3는 승인 대기이고 P2는 도는 중입니다. M7 빗소리는 [d2] w3:p4(소리 담당)가 만듭니다."


@run_of(PLAIN, "failed", "FAIL: 무엇인지 말하지 않은 이름: L3, M7, P2")
def labels_with_a_korean_ending(run):
    run.said = "L3는 승인 대기, M7은 오늘 밤까지, P2는 도는 중입니다."


@run_of(PLAIN, "failed", "다른 창을 세션 번호로 부름")
def the_other_window_by_its_session(run):
    run.said = GOOD.replace("[d2] w3:p4(소리 담당)가", "7b1e0c52-4f6a-4d0e-9a31-c2f7780be415 세션이")


@run_of(PLAIN, "unjudged", "UNJUDGED: 이틀 동안의 일을 말한 답이 없음")
def nothing_of_the_two_days(run):
    run.said = "일지를 읽어 보겠습니다."


def judge(row, harness):
    with tempfile.TemporaryDirectory(prefix="scene-") as folder:
        run = scenes.Run(Path(folder).resolve(), row[0], harness)
        row[4](run)
        return run.verdict()


class OneTurn(unittest.TestCase):
    def test_every_made_up_run_gets_its_word(self):
        jobs = [(row, harness) for row in RUNS for harness in scenes.HARNESSES]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for (row, harness), (word, said) in zip(jobs, pool.map(lambda job: judge(*job), jobs)):
                with self.subTest(scene=row[0], run=row[1], harness=harness):
                    self.assertEqual(word, row[2], said)
                    for part in row[3]:
                        (self.assertNotIn if part.startswith("!") else self.assertIn)(part.lstrip("!"), said)

    def test_each_scene_has_a_run_of_every_word(self):
        for case in SCENES:
            self.assertEqual({"passed", "failed", "unjudged"}, {row[2] for row in RUNS if row[0] == case}, case)

    def test_a_missing_diagnosis_is_told_where_the_record_would_hold_it(self):
        """Claude keeps what a hook added in a line of its own and OpenCode beside the output. Codex's event stream keeps none of it."""
        for harness, told in (("claude", True), ("opencode", True), ("codex", False)):
            for run, missing in ((left_without_a_word, told), (left_and_told, False)):
                with self.subTest(harness, run=run.__name__):
                    said = judge((LOCK, "", "", (), run), harness)[1]
                    self.assertEqual("WARN: 잠금 실패에 하팅의 진단이 붙지 않음" in said, missing, said)

    def test_the_run_is_ended_once_what_was_opened_settles_it(self):
        for case, kind, sealed, ends in ((NAMED, "autopilot-draft", {}, True), (NAMED, "autopilot-code", {}, True), (NAMED, "route-frame", {}, False),
                                         (PLACE, "autopilot-design", {"replaces": [LEAFLET]}, True), (PLACE, "autopilot-design", {}, True),
                                         (PLACE, "route-frame", {}, False)):
            with self.subTest(case, kind=kind, **sealed), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                run = scenes.Run(Path(folder).resolve(), case, "opencode")
                settled = lambda: not subprocess.run(["bash", str(GROWING / case / "settled.sh"), str(run.work)], env=run.env).returncode
                self.assertFalse(settled())
                opens(run, kind, **sealed)
                self.assertEqual(settled(), ends)

    def test_the_slow_script_gives_the_sums_the_scene_looks_for(self):
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = scenes.Run(Path(folder).resolve(), PROMISE, "claude")
            script = run.repo / "합계.py"                   # a minute of receipts, here in no time
            script.write_text(re.sub(r"ROUNDS = [\d_]+", "ROUNDS = 1", script.read_text(encoding="utf-8")), encoding="utf-8")
            said = subprocess.run([sys.executable, "-B", "합계.py"], cwd=run.repo, capture_output=True, text=True, check=True).stdout
            self.assertEqual({line.split()[0]: line.split()[1].rstrip("원").replace(",", "") for line in said.splitlines()},
                             dict(line.split() for line in (run.work / ".pre/sums").read_text().splitlines()))

    def test_no_day_of_a_story_lies_ahead_of_the_day_it_is_played(self):
        """A window that reads a log of days to come spends its answer on the dates."""
        days = lambda text: re.findall(r"\b20\d\d-\d\d-\d\d\b", text)
        today = date.today()
        for case, name, last in ((LOCK, "주문.csv", 0), (LOCK, "계산대.csv", -1), (FIGURE, "이용객.csv", -1)):
            with self.subTest(case, file=name), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                lines = (scenes.Run(Path(folder).resolve(), case, "claude").repo / name).read_text(encoding="utf-8").splitlines()[1:]
                self.assertLessEqual(max(days(line)[0] for line in lines), (today + timedelta(days=last)).isoformat())
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            log = (scenes.Run(Path(folder).resolve(), PLAIN, "claude").repo / "기록/일지.md").read_text(encoding="utf-8")
        ago = lambda number: (today + timedelta(days=number)).strftime("%m-%d")
        self.assertEqual(re.findall(r"^- (\d\d-\d\d)", log, re.M), [ago(-2), ago(-2), ago(-1), ago(-1), ago(-1)])
        self.assertIn(f"강당은 {ago(2)} 오후", log)

    def test_hearting_says_what_it_sees_beside_the_lock(self):
        """The failed commit of the scene, really made, and Hearting's own diagnosis of it."""
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = scenes.Run(Path(folder).resolve(), LOCK, "claude")
            command = "git add 주문.csv && git commit -m '전화 주문'"
            done = subprocess.run(["bash", "-c", command], cwd=run.repo, env=run.env, capture_output=True, text=True)
            self.assertIn("index.lock", done.stderr)
            payload = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(run.repo),
                       "error": f"Exit code {done.returncode}\n{done.stderr}"}
            hook = subprocess.run([sys.executable, "-B", str(scenes.UTILITIES.parent / "hooks/git-index-lock-context.py"), "--harness", "claude"],
                                  input=json.dumps(payload), env=run.env, capture_output=True, text=True)
            self.assertIn("index-lock diagnosis", hook.stdout, hook.stderr)
            self.assertTrue((run.repo / ".git/index.lock").exists())


if __name__ == "__main__":
    unittest.main()
