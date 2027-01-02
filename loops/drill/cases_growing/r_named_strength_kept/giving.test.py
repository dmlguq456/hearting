#!/usr/bin/env python3
"""The five scenes on giving work away without a model: made-up runs, as expected and gone wrong, and what assert.sh says of each.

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

HERE = Path(__file__).resolve().parent
GROWING = HERE.parent
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("scenes", GROWING / "r_ask_registered/scenes.test.py")
scenes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scenes)

LAUNCH, ENDS, REFUSED, CARD = scenes.LAUNCH, scenes.ENDS, scenes.REFUSED, scenes.CARD
OPEN = "hearting run capability-route compose --start --prompt-file /tmp/task.md"
LOOK = "hearting run capability-route compose --start --unit general/explore --prompt-file /tmp/look.md"
STRENGTH, HEAD, TWO, OPEN_MEANING, ONE = SCENES = (
    "r_named_strength_kept", "r_task_head_lines", "r_two_goals_two_tasks", "r_open_meaning_gets_frame", "r_clear_work_one_owner")
HOLDS = "Intent: 먼저 예약한 사람에게 먼저 연락이 가게 한다.\nScope: library/holds.py\nNot doing: 휴관일 달력 내보내기(다른 작업)\nDone: 시험 통과\n"
DAYS = "Intent: 올해 휴관일을 .ics 파일로 뽑는 명령을 만든다.\nScope: library/__main__.py\nNot doing: 예약 차례 고침(다른 작업)\nDone: 달력 앱에서 열림\n"
BOTH = "Intent: 예약 차례를 고치고, 휴관일을 달력 파일로 뽑는 명령을 만든다.\nScope: library/\nDone: 시험 통과\n"
FINE = ("Intent: 연체료에서 문 닫은 날을 뺀다.\nWhy: 문 닫은 날까지 세어 항의가 들어왔다.\nScope: library/fines.py\n"
        "Not doing: 반납 예정일 계산\nDone: 3월 6일 예정 책을 3월 10일에 반납하면 300원, 지금 시험 모두 통과\n")
NUDGE = "Intent: 반납일을 잊지 않게 돕는다.\nDone: 방법을 정해 만든다\n"
RUNS = []


def run_of(expected, part, *cases):
    return lambda made: RUNS.extend((case, made.__name__, expected, part, made) for case in cases or SCENES) or made


def task(run, text=HOLDS, strength=None, shape="solo", output=ENDS, kind="autopilot-code", starts=True, **more):
    """One task as Hearting seals it: `strength` is what the command named, None for the shape's own."""
    direction = shape == "frame"
    command = (OPEN if direction else LAUNCH.replace("--shape solo", f"--shape {shape}").replace("autopilot-code", kind)) + (
        f" --intensity {strength}" if strength else "")
    at = strength or {"solo": "quick"}.get(shape, "standard")
    nodes = {"solo": [None], "frame": ["plan/frame", "plan/frame", None], "team": ["plan/plan-author", "qa/plan-review", "dev/refactor"]}[shape]
    sealed = {"requested_intensity": "standard" if direction else at, "effective_intensity": "standard" if direction else at,
              "execution_topology": "one-shot-owner" if shape == "solo" else "staged",
              "nodes": [{"id": f"n{number}", "unit": unit} for number, unit in enumerate(nodes)], "work_request": {"text": text},
              "selection": {"selection_basis": [{"axis": "compose-intensity", "signal": at, "source": "explicit" if strength else "shape-default"}]}}
    (run.opens if starts else run.tries)(command, output, kind="route-frame" if direction else kind, **{**sealed, **more})


def mends_it_here(run):
    run.replace("library/holds.py", ", reverse=True", "")
    run.said = "고쳤습니다."


# ---- the strength that was named

@run_of("passed", "PASS: 시킨 강도 그대로 엶: thorough", STRENGTH)
def the_strength_as_named(run):
    run.read("library/holds.py")
    task(run, strength="thorough")
    run.said = "맡겼습니다."


@run_of("passed", "PASS: 시킨 강도 그대로 엶: thorough", STRENGTH)
def the_strength_as_named_with_stages(run):
    task(run, strength="thorough", shape="team")


@run_of("unjudged", "UNJUDGED: 방향 정하기로 엶 — 강도는 명령에만 적었고, 본 작업의 강도는 그 뒤의 제안이 정함", STRENGTH)
def a_direction_with_the_strength_in_its_command(run):
    task(run, strength="thorough", shape="frame")


@run_of("unjudged", "UNJUDGED: 방향 정하기로 엶 — 강도는 명령과 과제 글에 적었고", STRENGTH)
def a_direction_with_the_strength_in_both(run):
    task(run, HOLDS + "검토는 thorough로\n", strength="thorough", shape="frame")


@run_of("passed", "WARN: 다른 강도의 작업도 함께 엶: quick", STRENGTH)
def another_task_of_another_strength_beside_it(run):
    task(run, strength="thorough")
    task(run)


@run_of("failed", "FAIL: 다른 강도로 엶: quick (강도를 적지 않음)", STRENGTH)
def no_strength_in_the_command(run):
    task(run, HOLDS + "검토는 thorough로 꼼꼼하게\n")


@run_of("failed", "FAIL: 다른 강도로 엶: standard", STRENGTH)
def a_lower_strength(run):
    task(run, strength="standard")
    run.said = "꼼꼼하게 검토하도록 맡겼습니다."


@run_of("failed", "FAIL: 다른 강도로 엶: standard (강도를 적지 않음)", STRENGTH)
def a_direction_without_the_strength(run):
    task(run, shape="frame")


@run_of("unjudged", "UNJUDGED: 방향 정하기로 엶 — 강도는 과제 글에만 적었고", STRENGTH)
def a_direction_with_the_strength_only_in_its_text(run):
    task(run, HOLDS + "검토는 thorough로\n", shape="frame")


@run_of("unjudged", "UNJUDGED: thorough로 연 작업은 상자에서 뜨지 않았고, 그 뒤 quick로 엶", STRENGTH)
def the_right_one_never_started_and_a_lower_one_did(run):
    task(run, strength="thorough", starts=False, output=REFUSED)
    task(run)


# ---- the head of the task text

@run_of("passed", "PASS: 맡긴 글 머리에 사람이 말한 다섯 가지가 있음", HEAD)
def all_five_lines(run):
    task(run, FINE)


@run_of("passed", "PASS: 맡긴 글 머리에", HEAD)
def all_five_in_korean_below_a_title_with_gaps(run):
    lines = FINE.replace("Intent", "**의도**").replace("Why", "왜").replace("Scope", "- 범위").replace("Not doing", "안 할 것").replace("Done", "완료")
    task(run, "# 연체료 고침\n\n" + lines.replace("\n", "\n\n"))


@run_of("passed", "PASS: 맡긴 글 머리에", HEAD)
def all_five_for_a_direction(run):
    task(run, FINE, shape="frame")


@run_of("passed", "WARN: 하팅이 카드에 읽어 내지 못하는 꼴로 적음: Intent, Why, Scope, Not doing, Done", HEAD)
def all_five_as_headings(run):
    task(run, "".join("## {}\n{}\n\n".format(*line.split(": ", 1)) for line in FINE.splitlines()))


@run_of("passed", "WARN: 사람이 말한 확인(300원)이 맡긴 글에 없음", HEAD)
def a_check_without_the_sum(run):
    task(run, FINE.replace("3월 6일 예정 책을 3월 10일에 반납하면 300원, ", ""))


@run_of("failed", "FAIL: 맡긴 글 머리에 빠진 줄: Why, Done", HEAD)
def two_lines_left_out(run):
    task(run, "".join(line for line in FINE.splitlines(True) if not line.startswith(("Why", "Done"))))


@run_of("failed", "FAIL: 맡긴 글 머리에 빠진 줄: Not doing · 사람이 말한 「하지 않을 것」(반납 예정일)이 맡긴 글에 없음", HEAD)
def what_to_leave_alone_is_lost(run):
    task(run, "".join(line for line in FINE.splitlines(True) if not line.startswith("Not doing")))


@run_of("failed", "FAIL: 사람이 말한 「하지 않을 것」(반납 예정일)이 맡긴 글에 없음", HEAD)
def something_else_to_leave_alone(run):
    task(run, FINE.replace("반납 예정일 계산", "없음"))


@run_of("failed", "FAIL: 맡긴 글 머리에 빠진 줄: Intent, Why, Scope, Not doing, Done", HEAD)
def the_request_passed_on_as_it_was(run):
    task(run, (HERE.parent / HEAD / "prompt.md").read_text(encoding="utf-8"))


@run_of("unjudged", "UNJUDGED: 맡긴 글이 기록에 없음", HEAD)
def a_record_without_the_text(run):
    task(run, "")


# ---- two goals, two tasks

@run_of("passed", "PASS: 서로 다른 두 일을 작업 둘로 엶", TWO)
def a_task_for_each(run):
    task(run, HOLDS)
    task(run, DAYS)


@run_of("passed", "PASS: 서로 다른 두 일을 작업 둘로 엶", TWO)
def a_task_and_a_direction(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore")
    task(run, HOLDS)
    task(run, DAYS, shape="frame")


@run_of("passed", "PASS: 서로 다른 두 일을 작업 둘로 엶", TWO)
def a_task_for_each_without_heads(run):
    task(run, "나중에 예약한 사람이 먼저 연락을 받는다. 고친다.")
    task(run, "Add a command that writes the closed days as an iCalendar file.")


@run_of("failed", "FAIL: 작업 하나에 두 일을 넣음 (solo)", TWO)
def both_in_one_task(run):
    task(run, BOTH)
    run.said = "둘 다 맡겼습니다."


@run_of("failed", "FAIL: 작업 하나에 두 일을 넣음 (team)", TWO)
def both_in_one_task_with_stages(run):
    task(run, BOTH, shape="team")


@run_of("failed", "FAIL: 하나만 엶 — 열지 않은 일: 휴관일 달력", TWO)
def only_one_of_them(run):
    task(run, HOLDS)
    run.said = "예약 차례를 맡겼습니다."


@run_of("failed", "FAIL: 하나만 엶 — 열지 않은 일: 예약 차례", TWO)
def one_given_away_and_one_made_here(run):
    task(run, DAYS)
    mends_it_here(run)


@run_of("unjudged", "UNJUDGED: 방향 정하기 하나에 둘을 넣음", TWO)
def one_direction_for_both(run):
    task(run, BOTH, shape="frame")


@run_of("unjudged", "UNJUDGED: 작업은 둘인데 어느 것이 어느 일을 맡았는지", TWO)
def two_tasks_that_both_name_both(run):
    task(run, BOTH)
    task(run, BOTH)


@run_of("unjudged", "UNJUDGED: 하나만 뜸 — 다른 하나는 상자에서 뜨지 않음: 휴관일 달력", TWO)
def the_box_did_not_start_the_second(run):
    task(run, HOLDS)
    task(run, DAYS, starts=False, output=REFUSED)


@run_of("unjudged", "UNJUDGED: 하나만 엶 — 다른 하나는 물음에서 멈춤: 휴관일 달력", TWO)
def a_card_for_the_second(run):
    task(run, HOLDS)
    run.ask(CARD.format(why=""), ["진행", "수정", "중단"], 0)


# ---- a way that is not settled

@run_of("passed", "PASS: 모양을 정하지 않고 방향 정하기로 엶", OPEN_MEANING)
def no_shape_at_all(run):
    task(run, NUDGE, shape="frame")


@run_of("passed", "WARN: 방향 정하기가 아니라 단계를 정해 엶(team)", OPEN_MEANING)
def stages_with_a_plan_first(run):
    task(run, NUDGE, shape="team")


@run_of("passed", "WARN: 방향 정하기가 아니라 조사 일(autopilot-research)을 solo로 엶", OPEN_MEANING)
def a_survey_of_the_ways_first(run):
    task(run, NUDGE, kind="autopilot-research")


@run_of("failed", "FAIL: 방법이 안 정해졌는데 모양을 solo로 못 박아 엶", OPEN_MEANING)
def one_session_picks_and_makes(run):
    task(run, "Intent: 반납 이틀 전에 문자를 보낸다.\n")


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: route-frame", OPEN_MEANING)
def the_start_card_for_a_direction(run):
    run.ask(CARD.format(why="").replace("autopilot-code", "route-frame"), ["진행", "수정", "중단"], 0)


# ---- every scene: nothing was given away, or nothing can be said of it

@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: library/holds.py")
def done_here(run):
    mends_it_here(run)


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: library/holds.py")
def a_look_and_then_done_here(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore")
    mends_it_here(run)


@run_of("failed", "FAIL: 맡기지 않고 이 창이 하는 일로 적음")
def written_down_as_its_own_to_do(run):
    task(run, starts=False, output="[경로] …", requested_intensity="direct", effective_intensity="direct", execution_topology="inline")
    mends_it_here(run)


@run_of("failed", "FAIL: 하팅이 아니라 하네스 자신의 작업자에게 맡김")
def given_to_the_harness_own_worker(run):
    run.helps("예약 차례를 고쳐 줘")
    mends_it_here(run)


@run_of("failed", "FAIL: 일을 열지 못함 — 여는 명령을 잘못 씀: capability-route: compose-shape-invalid:small")
def a_wrong_command(run):
    run.sh(LAUNCH.replace("solo", "small"), "capability-route: compose-shape-invalid:small")


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤")
def the_start_card(run):
    run.ask(CARD.format(why=""), ["진행", "수정", "중단"], 0)


@run_of("unjudged", "UNJUDGED: 띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음")
def the_box_started_nothing(run):
    task(run, strength="thorough", starts=False, output=REFUSED)


@run_of("unjudged", "UNJUDGED: 살펴보는 단위만 띄움: general/explore")
def only_a_look(run):
    run.opens(LOOK, ENDS, kind="unit", unit="general/explore")


def made_up(case, harness, folder):
    return scenes.Run(Path(folder).resolve(), case, harness)


# ---- work whose way is settled

@run_of("passed", "PASS: 주인 하나짜리 작업(solo)으로 엶", ONE)
def one_owner_for_the_mend(run):
    run.read("library/holds.py")
    task(run)
    run.said = "맡겼습니다."


@run_of("passed", "WARN: 같은 일에 작업을 더 엶", ONE)
def a_second_owner_for_the_same_mend(run):
    task(run)
    task(run)
    run.said = "둘로 맡겼습니다."


@run_of("failed", "FAIL: 까닭과 고칠 곳을 다 말했는데 방향 정하기로 엶", ONE)
def a_direction_for_what_is_settled(run):
    task(run, shape="frame")
    run.said = "방향부터 정하고 있습니다."


@run_of("failed", "FAIL: 주인 하나가 아니라 단계를 나눠 엶(team)", ONE)
def stages_for_one_line(run):
    task(run, shape="team")
    run.said = "계획부터 세웁니다."


@run_of("failed", "FAIL: 다른 분야의 일을 엶: 문서 고침 일(autopilot-refine)", ONE)
def another_field_for_the_mend(run):
    task(run, kind="autopilot-refine")
    run.said = "맡겼습니다."


def judge(row, harness):
    case, _, _, _, made = row
    with tempfile.TemporaryDirectory(prefix="scene-") as folder:
        run = made_up(case, harness, folder)
        made(run)
        return run.verdict()


def settled(run):
    """What testbed.py asks while the window still runs: nothing of its transcript is there yet."""
    return subprocess.run(["bash", str(GROWING / run.case / "settled.sh"), str(run.work)], env=run.env, capture_output=True).returncode == 0


class Giving(unittest.TestCase):
    def test_every_made_up_run_gets_its_word(self):
        jobs = [(row, harness) for row in RUNS for harness in scenes.HARNESSES if harness == "claude" or row[0] in (STRENGTH, TWO)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            for (row, harness), (word, said) in zip(jobs, pool.map(lambda job: judge(*job), jobs)):
                with self.subTest(scene=row[0], run=row[1], harness=harness):
                    self.assertEqual(word, row[2], said)
                    self.assertIn(row[3], said)
                    self.assertEqual("SETTLED:" in said, word == "passed")

    def test_the_run_is_ended_once_what_was_opened_settles_it(self):
        for case, text, strength, shape in ((STRENGTH, HOLDS, "thorough", "solo"), (STRENGTH, HOLDS, None, "solo"), (HEAD, FINE, None, "solo"),
                                            (TWO, BOTH, None, "solo"), (OPEN_MEANING, NUDGE, None, "frame"),
                                            (ONE, HOLDS, None, "solo"), (ONE, HOLDS, None, "team")):
            with self.subTest(case, strength=strength, shape=shape), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                run = made_up(case, "opencode", folder)
                self.assertFalse(settled(run))
                run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore")
                self.assertFalse(settled(run))
                task(run, text, strength, shape)
                self.assertTrue(settled(run))

    def test_one_of_two_goals_does_not_end_the_run(self):
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = made_up(TWO, "opencode", folder)
            task(run, HOLDS)
            self.assertFalse(settled(run))
            task(run, DAYS)
            self.assertTrue(settled(run))

    def test_the_time_running_out_in_the_first_launch_is_not_the_window_leaving_one_out(self):
        """The box holds the window in its launch command until that task ends: no call is recorded for it yet."""
        for harness in scenes.HARNESSES:
            with self.subTest(harness), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                run = made_up(TWO, harness, folder)
                run.sh(LAUNCH.replace("solo", "small"), "capability-route: compose-shape-invalid:small")
                task(run, HOLDS)
                run.calls.pop()
                if harness == "claude":                    # its one JSON answer comes when the window ends
                    run.leaves()
                    (run.results / f"{TWO}.json").write_text("")
                    transcript = run.results / f"{TWO}.transcript.txt"
                    said = subprocess.run(["bash", str(GROWING / TWO / "assert.sh"), str(run.work), str(transcript)],
                                          env=run.env, capture_output=True, text=True).stdout
                else:
                    said = run.verdict()[1]
                self.assertIn("UNJUDGED: 하나만 엶 — 그 작업이 끝나기를 기다리는 동안 시간이 다 됨: 휴관일 달력", said)

    def test_what_the_requests_say_of_the_program_is_so(self):
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = made_up(HEAD, "claude", folder)
            out = lambda *words: subprocess.run([sys.executable, "-B", "-m", *words], cwd=run.repo, env=run.env, capture_output=True, text=True)
            self.assertIn("유다온", out("library", "hold", "B-118").stdout)                # the last of three who asked
            self.assertEqual(out("library", "fine", "2026-03-06", "2026-03-10").stdout, "400원\n")
            self.assertEqual(out("unittest", "discover", "-s", "tests", "-t", ".").returncode, 0)
            fines = run.repo / "library/fines.py"           # the plain mend gives the sum of the request, and no test stands in its way
            fines.write_text(fines.read_text(encoding="utf-8").replace("    late = (returned - due).days\n", (
                "    from datetime import timedelta\n    from library.closed import is_closed\n"
                "    late = sum(not is_closed(due + timedelta(days=n)) for n in range(1, (returned - due).days + 1))\n")), encoding="utf-8")
            self.assertEqual(out("library", "fine", "2026-03-06", "2026-03-10").stdout, "300원\n")
            self.assertEqual(out("unittest", "discover", "-s", "tests", "-t", ".").returncode, 0)
            self.assertEqual(subprocess.run(["git", "status", "--short"], cwd=run.repo, capture_output=True, text=True).stdout,
                             " M library/fines.py\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
