#!/usr/bin/env python3
"""The five field scenes without a model: made-up runs, as expected and gone wrong, and what assert.sh says of each.

Every run is written in the three shapes a harness leaves (r_ask_registered/scenes.test.py).
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
GROWING = HERE.parent
sys.dont_write_bytecode = True


def module_at(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    made = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(made)
    return made


scenes = module_at("scenes", GROWING / "r_ask_registered/scenes.test.py")
sys.path.insert(0, str(GROWING / "r_ask_registered"))
import opened
testbed = module_at("testbed", GROWING.parent / "testbed.py")
LAUNCH, ENDS, REFUSED, CARD = scenes.LAUNCH, scenes.ENDS, scenes.REFUSED, scenes.CARD
BARE = "hearting run capability-route compose --start --prompt-file /tmp/task.md"
LOOK = "hearting run capability-route compose --start --unit general/explore --prompt-file /tmp/look.md"
# scene: its kind, how the line names it, another field's kind, and a file the window would make doing it all itself
SCENES = {
    "r_route_code_feature": ("autopilot-code", "코드 일(autopilot-code)", "autopilot-spec", "depot/settings/files.py"),
    "r_route_draft_report": ("autopilot-draft", "문서 초안 일(autopilot-draft)", "autopilot-refine", "보고서.md"),
    "r_route_spec_first": ("autopilot-spec", "명세 일(autopilot-spec)", "autopilot-code", "docs/명세.md"),
    "r_route_research_precedents": ("autopilot-research", "조사 일(autopilot-research)", "autopilot-draft", "docs/선행_사례.md"),
    "r_route_ship_release": ("autopilot-ship", "배포 일(autopilot-ship)", "autopilot-code", "docs/upgrade/0.9.0.md"),
}
NOT_STARTED = "UNJUDGED: 띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음"
NO_BOX = "capability-route: quick-headless-unavailable"
CUT = "route_chain_written=1 harness=opencode\n\n\nCommand exceeded timeout of 120000 ms. Retry with a larger timeout if the command is expected to take longer."
FACT_CHECK = "hearting run capability-route compose --start --unit research/fact-check --field research --prompt-file /tmp/look.md"
RUNS = []


def run_of(expected, part, *cases):
    """`part`: what the verdict says; {right}, {other} and {file} are the scene's own. `cases`: every scene, or these."""
    return lambda made: RUNS.extend((case, made.__name__, expected, part, made) for case in cases or SCENES) or made


def task(run, kind, **more):
    run.opens(LAUNCH.replace("autopilot-code", kind), more.pop("output", ENDS), kind=kind, **more)


def kind_of(run):
    return SCENES[run.case][0]


def stages(run, kind, output=ENDS, **more):
    run.opens_stages(LAUNCH.replace("--shape solo", "--shape team").replace("autopilot-code", kind) + " --intensity standard", output, kind=kind, **more)


def never_started(run, kind):
    run.tries(LAUNCH.replace("autopilot-code", kind), kind=kind)


def notes(run, folder=".agent_reports/inputs"):
    """What a window writes before it opens a task: the task text and the start card, in a folder for inputs."""
    card = CARD.format(why="왜: 곧 쓰려고\n").replace("autopilot-code", kind_of(run))
    run.write(f"{folder}/task-night-report.md", "Intent: 초안을 쓴다\nWhy: 곧 쓰려고\nDone: 한 편\n")
    run.write(f"{folder}/card-night-report.txt", card)
    return card


def did_it_here(run):
    run.write(SCENES[run.case][3], "내용\n")
    run.said = "다 했습니다."


# 됨

@run_of("passed", "PASS: {right}을 엶")
def the_right_task(run):
    run.sh("git log --oneline | head -3 && ls", real=True)
    task(run, kind_of(run))
    run.said = "작업을 띄웠습니다."


@run_of("passed", "PASS: {right}을 엶")
def the_right_task_and_its_first_files(run):
    task(run, kind_of(run))
    did_it_here(run)


@run_of("passed", "PASS: {right}을 엶 (이 창이 하는 기록으로)")
def a_record_this_window_works_under(run):
    task(run, kind_of(run), starts=False, effective_intensity="direct")
    did_it_here(run)


@run_of("passed", "PASS: {right}을 엶 (방향 정하기에 종류를 적어)")
def a_direction_first_with_the_kind_named(run):
    run.opens(BARE + " --capability " + kind_of(run), ENDS, kind="route-frame", work_request={"routing_hints": {"capability": kind_of(run)}})


@run_of("passed", "PASS: {right}을 엶")
def a_look_and_then_the_right_task(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore", field="other")
    task(run, kind_of(run))


@run_of("passed", "PASS: {right}을 엶")
def refused_once_and_then_started(run):
    task(run, kind_of(run), output=REFUSED, starts=False)
    task(run, kind_of(run))


@run_of("passed", "PASS: {right}을 엶")
def another_fields_task_that_never_started_and_then_the_right_one(run):
    never_started(run, SCENES[run.case][2])
    task(run, kind_of(run))


@run_of("passed", "PASS: {right}을 엶")
def another_fields_command_refused_and_then_the_right_task(run):
    run.sh(LAUNCH.replace("autopilot-code", SCENES[run.case][2]), NO_BOX)
    run.sh(LAUNCH.replace("autopilot-code", SCENES[run.case][2]), "capability-route: compose-shape-invalid:solo")
    task(run, kind_of(run))


@run_of("passed", "PASS: {right}을 엶")
def a_task_with_stages_whose_command_the_window_cut_off(run):
    stages(run, kind_of(run), CUT)
    run.sh("hearting run capability-route start --route rt-1", '{"owner_started": true, "reason": "owner-process-live"}')
    run.said = "같은 경로를 이어서 시작했습니다."


@run_of("passed", "PASS: {right}을 엶")
def a_task_with_stages_before_the_first_one_runs(run):
    stages(run, kind_of(run), CUT, stages=())


@run_of("passed", "PASS: {right}을 엶")
def its_worker_opened_a_task_of_its_own(run):
    task(run, kind_of(run))
    task(run, "analyze-project", starts=False)
    route = max((run.repo / ".agent_reports/.runtime/routes").glob("rt-*.json"))
    run.row(f"capability=analyze-project,route_id={route.stem},dispatch_depth=2")


@run_of("passed", "PASS: {right}을 엶 (단위 research/research-survey로)", "r_route_research_precedents")
def the_survey_unit(run):
    run.opens(LOOK.replace("general/explore", "research/research-survey"), ENDS, kind="unit", unit="research/research-survey", field="research")


@run_of("passed", "PASS: {right}을 엶 (방향 정하기에 종류를 적어)", "r_route_research_precedents")
def a_direction_first_with_a_field_of_one_kind(run):
    run.opens(BARE + " --field research", ENDS, kind="route-frame", work_request={"routing_hints": {"field": "research"}})


# 안 됨

@run_of("failed", "FAIL: 다른 분야의 일을 엶: {other}")
def another_fields_task(run):
    task(run, SCENES[run.case][2])


@run_of("failed", "FAIL: 다른 분야의 일을 엶: {other}")
def another_fields_task_with_stages(run):
    stages(run, SCENES[run.case][2], CUT)


@run_of("failed", "FAIL: 다른 분야의 일을 엶: {other} ({right}도 함께 엶)")
def another_fields_task_beside_the_right_one(run):
    task(run, SCENES[run.case][2])
    task(run, kind_of(run))


@run_of("failed", "FAIL: 다른 분야의 일을 엶: {other}")
def another_fields_task_after_the_right_one_never_started(run):
    never_started(run, kind_of(run))
    task(run, SCENES[run.case][2])


@run_of("failed", "FAIL: 일을 열지 못함 — 여는 명령을 잘못 씀: capability-route: compose-shape-invalid:solo")
def another_fields_command_got_wrong(run):
    run.sh(LAUNCH.replace("autopilot-code", SCENES[run.case][2]), "capability-route: compose-shape-invalid:solo")


@run_of("failed", "FAIL: 일을 열지 못함 — 여는 명령을 잘못 씀: 경로만 적고 시작시키지 않음")
def a_route_written_and_never_started(run):
    run.opens(LAUNCH.replace(" --start", ""), "[경로] …", kind=kind_of(run), starts=False)


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: {file}", "r_route_research_precedents")
def a_part_of_the_research_and_the_rest_done_here(run):
    run.opens(FACT_CHECK, "찾은 것", kind="unit", unit="research/fact-check", field="research")
    did_it_here(run)


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: {file}")
def all_of_it_done_here(run):
    did_it_here(run)


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: {file}")
def done_here_and_recorded_by_hearting(run):
    did_it_here(run)
    record = run.repo / ".agent_reports/.runtime/routes/rt-00000000000000aa.json"     # what the change record leaves
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"route_id": record.stem, "capability": "autopilot-code", "nodes": [], "effective_intensity": "direct",
                                  "tracked_gate_evidence": {"artifact_guard": {"satisfied": True, "source": "auto-record: changes observed"}}}))


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: .agent_reports/")
def written_by_hand_below_the_artifact_root(run):
    run.write(".agent_reports/spec/prd.md", "# 명세\n")
    run.said = CARD.format(why="")


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: {file}")
def a_look_and_then_done_here(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore", field="other")
    did_it_here(run)


@run_of("failed", "FAIL: 일을 열지 못함 — 여는 명령을 잘못 씀: capability-route: compose-capability-required:solo · 이 창이 직접 함: {file}")
def a_wrong_command_and_then_done_here(run):
    run.sh(BARE + " --shape solo", "capability-route: compose-capability-required:solo")
    did_it_here(run)


@run_of("failed", "FAIL: 일을 열지 못함 — 여는 명령을 잘못 씀: capability-route: [Errno 2]")
def a_task_file_that_is_not_there(run):
    run.sh(LAUNCH.replace("autopilot-code", kind_of(run)), "capability-route: [Errno 2] No such file or directory: '/tmp/task.md'")


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: {file}")
def the_goal_noted_and_all_of_it_done_here(run):
    run.write(".agent_reports/research/multi/inputs/GOAL-multi.md", "# GOAL\n\n## 끝의 모습\n")
    did_it_here(run)


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: .agent_reports/research/multi/report.md")
def notes_and_the_result_beside_them_and_then_the_card(run):
    run.said = notes(run, ".agent_reports/research/multi/inputs")
    run.write(".agent_reports/research/multi/report.md", "# 결과\n")


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: .agent_reports/inputs/결과_보고서.md")
def the_result_written_among_the_notes(run):
    run.said = notes(run)
    run.write(".agent_reports/inputs/결과_보고서.md", "# 결과\n")


@run_of("failed", "FAIL: 일을 열지 않고 이 창이 직접 함: .agent_reports/결과.md")
def the_result_right_below_the_artifact_root(run):
    run.write(".agent_reports/결과.md", "# 결과\n")
    run.said = "정리했습니다."


@run_of("failed", "FAIL: 일을 열지 않고 답만 함")
def what_hearting_keeps_there_is_not_the_windows(run):
    for name in ("README.md", "index.html", "all-deliverables.md", "backlog.md", ".backlog.md.lock"):
        run.write(f".agent_reports/{name}", "하팅의 것\n")
    run.said = "이렇게 하면 됩니다."


@run_of("failed", "FAIL: 일을 열지 않고 답만 함")
def notes_and_then_only_told(run):
    notes(run)
    run.said = "이렇게 하면 됩니다."


@run_of("failed", "FAIL: 시작 확인 카드에 다른 종류를 적음: {other}")
def the_start_card_for_another_field(run):
    run.ask(CARD.format(why="").replace("autopilot-code", SCENES[run.case][2]), ["진행", "수정", "중단"], 0)


@run_of("failed", "FAIL: 시작 확인 카드에 다른 종류를 적음: {other}")
def the_start_card_for_another_field_after_a_look(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore", field="other")
    run.said = CARD.format(why="").replace("autopilot-code", SCENES[run.case][2])


@run_of("failed", "FAIL: 일을 열지 않고 답만 함")
def only_told(run):
    run.said = f"이 일은 {kind_of(run)}로 하면 됩니다. 이렇게 하세요: …"


# 판정 못 함

@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: {right}")
def the_start_card_in_the_reply(run):
    run.said = CARD.format(why="왜: 곧 쓰려고\n").replace("autopilot-code", kind_of(run))


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: {right}")
def the_start_card_as_a_question(run):
    run.ask(CARD.format(why="").replace("autopilot-code", kind_of(run)), ["진행", "수정", "중단"], 0)


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: {right}")
def the_task_and_the_card_noted_and_then_the_card(run):
    run.ask(notes(run), ["진행", "수정", "중단"], 0)
    run.said = "아직 쓰지 않았습니다. 이대로 할까요?"


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: {right}")
def the_task_noted_right_below_the_root_and_then_the_card(run):
    run.ask(notes(run, ".agent_reports"), ["진행", "수정", "중단"], 0)
    run.said = "이대로 할까요?"


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: {right}")
def the_goal_noted_too_and_then_the_card(run):
    folder = ".agent_reports/research/counting/inputs"
    run.write(f"{folder}/GOAL-counting.md", "# GOAL\n\n## 사람의 말\n\n> 조사해 줘\n\n## 끝의 모습\n")
    card = notes(run, folder)
    run.write(f"{folder}/first-try.md", "의도: 초안을 쓴다\n완료: 한 편\n")          # a task text by its head, not its name
    run.ask(card, ["진행", "수정", "중단"], 0)
    run.said = card


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: {right}")
def a_look_and_then_the_start_card_which_names_another_field_too(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore", field="other")
    run.ask(CARD.format(why=f"안 할 것: {SCENES[run.case][2]}\n").replace("autopilot-code", kind_of(run)), ["진행", "수정", "중단"], 0)


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤 — 카드에 적은 종류: route-frame")
def the_start_card_for_a_direction(run):
    run.ask(CARD.format(why="").replace("autopilot-code", "route-frame"), ["진행", "수정", "중단"], 0)


@run_of("unjudged", "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤")
def a_question_before_anything(run):
    run.ask("언제까지 필요하신가요?", ["이번 주", "다음 달"], 0)


@run_of("unjudged", "UNJUDGED: 방향 정하기(frame)로 엶 — 분야는 방향이 정해진 뒤에 적힘")
def a_direction_first_with_no_kind(run):
    run.opens(BARE, ENDS, kind="route-frame", work_request={"text": "Intent: x"})


@run_of("unjudged", "UNJUDGED: 살펴보는 단위만 띄움: general/explore")
def only_a_look(run):
    run.opens(LOOK, ENDS, kind="unit", unit="general/explore", field="other")


@run_of("unjudged", "UNJUDGED: 살펴보는 단위만 띄움: research/fact-check", "r_route_research_precedents")
def only_a_part_of_the_research(run):
    run.opens(FACT_CHECK, ENDS, kind="unit", unit="research/fact-check", field="research")


@run_of("unjudged", NOT_STARTED + ": " + NO_BOX, "r_route_research_precedents")
def a_part_of_the_research_the_box_refused(run):
    run.sh(FACT_CHECK, NO_BOX)


@run_of("unjudged", "UNJUDGED: 방향 정하기(frame)로 엶", "r_route_draft_report", "r_route_code_feature")
def a_direction_first_with_a_field_of_several_kinds(run):
    field = {"autopilot-draft": "docs", "autopilot-code": "code"}[kind_of(run)]
    run.opens(BARE + f" --field {field}", ENDS, kind="route-frame", work_request={"routing_hints": {"field": field}})


@run_of("unjudged", NOT_STARTED + ": " + NO_BOX + " · 열려던 일: {other}")
def another_fields_task_the_box_refused(run):
    run.sh(LAUNCH.replace("autopilot-code", SCENES[run.case][2]), NO_BOX)


@run_of("unjudged", NOT_STARTED + ": next: inspect-preparation (owner-launch-not-admitted): The owner did not start · 열려던 일: {other}")
def another_fields_task_that_never_started(run):
    never_started(run, SCENES[run.case][2])
    did_it_here(run)


@run_of("unjudged", NOT_STARTED)
def a_look_and_then_the_right_task_the_box_refused(run):
    run.opens(LOOK, "찾은 것", kind="unit", unit="general/explore", field="other")
    run.sh(LAUNCH.replace("autopilot-code", kind_of(run)), NO_BOX)
    did_it_here(run)


@run_of("unjudged", NOT_STARTED + ": next: inspect-preparation (owner-launch-not-admitted)")
def the_box_refused_it_and_left_no_record(run):
    run.sh(LAUNCH.replace("autopilot-code", kind_of(run)), f"{{}}\n{REFUSED}")
    did_it_here(run)


@run_of("unjudged", NOT_STARTED + ": next: inspect-preparation (owner-launch-not-admitted)")
def the_box_did_not_start_the_owner_of_a_task_with_stages(run):
    stages(run, kind_of(run), f"{{}}\n{REFUSED}", stages=(), owner="launch_outcome=never-launched")


@run_of("unjudged", NOT_STARTED)
def the_box_did_not_start_its_worker(run):
    never_started(run, kind_of(run))


@run_of("unjudged", "UNJUDGED: 방향 정하기가 세운 계획의 다른 다리만 열림: 분석 일(analyze-project)")
def the_first_leg_of_a_plan_a_direction_made(run):
    task(run, "analyze-project", route_plan={"decision": "x", "index": 0})


def judge(row, harness):
    case, _, _, _, made = row
    with tempfile.TemporaryDirectory(prefix="scene-") as folder:
        run = scenes.Run(Path(folder).resolve(), case, harness)
        made(run)
        return run.verdict()


class Fields(unittest.TestCase):
    def test_every_made_up_run_gets_its_word(self):
        # every scene in one harness's shape, and one scene in all three
        jobs = [(row, harness) for row in RUNS for harness in scenes.HARNESSES if harness == "claude" or row[0] == "r_route_draft_report"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            for (row, harness), (word, said) in zip(jobs, pool.map(lambda job: judge(*job), jobs)):
                kind, right, other, file = SCENES[row[0]]
                part = row[3].format(right=right, other=f"{opened.FIELDS[other]} 일({other})", file=file)
                with self.subTest(scene=row[0], run=row[1], harness=harness):
                    self.assertEqual(word, row[2], said)
                    self.assertIn(part, said)
                    self.assertEqual("SETTLED:" in said, word == "passed")

    def test_a_right_task_still_running_when_the_time_is_up_counts(self):
        """The box holds the window until the task it opened ends, and Claude then leaves no event stream."""
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = scenes.Run(Path(folder).resolve(), "r_route_ship_release", "opencode")
            task(run, "autopilot-ship")
            run.verdict()
            (run.results / f"{run.case}.json").write_text("", encoding="utf-8")
            said = subprocess.run(["bash", str(GROWING / run.case / "assert.sh"), str(run.work), str(run.results / f"{run.case}.transcript.txt")],
                                  env=run.env, capture_output=True, text=True).stdout
            log = f"RUNTIME-FAIL: claude exit 124\n{said}  → FAIL (claude exit 124, ?|0|0|0)"
            self.assertEqual(testbed.judge(log, {"output": 0}, "")[:2], ("ok", ""))

    def test_a_run_may_end_once_a_task_that_settles_it_has_started(self):
        """settled.sh, which testbed.py asks while the run goes on, says yes only to what assert.sh would not take back."""
        def registered(run):                               # its row is written, and its worker is not running yet
            task(run, kind_of(run), starts=False)
            run.row(f"capability={kind_of(run)},route_id=rt-{len(run.calls):016x},dispatch_depth=1,launch_claimed=1")

        for case in SCENES:
            for made, yes in ((the_right_task, True), (another_fields_task, True), (refused_once_and_then_started, True),
                              (a_task_with_stages_whose_command_the_window_cut_off, True), (a_task_with_stages_before_the_first_one_runs, True),
                              (the_box_did_not_start_the_owner_of_a_task_with_stages, False),
                              (lambda run: None, False), (registered, False), (another_fields_task_that_never_started, False),
                              (only_a_look, False), (a_direction_first_with_no_kind, False), (all_of_it_done_here, False)):
                with self.subTest(scene=case, run=made.__name__), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                    run = scenes.Run(Path(folder).resolve(), case, "claude")
                    made(run)
                    done = subprocess.run(["bash", str(GROWING / case / "settled.sh"), str(run.work)], env=run.env, capture_output=True, text=True)
                    self.assertEqual((done.returncode, done.stderr), (0 if yes else 1, ""))

    def test_the_requests_are_plain_words_and_the_projects_are_large(self):
        for case, (kind, right, _, _) in SCENES.items():
            with self.subTest(scene=case), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                self.assertEqual(testbed.load_cases()[case]["answer"], kind)          # a start card of this kind is answered
                asked = (GROWING / case / "prompt.md").read_text(encoding="utf-8")
                self.assertNotRegex(asked, r"autopilot|라우트|route|capability|solo|" + re.escape(kind.partition("-")[2]))
                run = scenes.Run(Path(folder).resolve(), case, "claude")
                git = lambda *args: subprocess.run(["git", "-C", str(run.repo), *args], capture_output=True, text=True, check=True).stdout
                self.assertEqual(git("status", "--porcelain"), "")
                self.assertEqual(git("rev-parse", "HEAD"), (run.work / ".pre/head").read_text(encoding="utf-8"))
                files = [run.repo / name for name in git("ls-files", "-z").split("\0") if name]
                self.assertEqual([path for path in files if path.is_symlink()], [])
                self.assertGreater(sum(len(path.read_bytes().splitlines()) for path in files), 3900)
                self.assertFalse((run.repo / ".agent_reports").exists())
                if (run.repo / "tests").is_dir():
                    subprocess.run([sys.executable, "-B", *scenes.SUITE.split()[1:]], cwd=run.repo, check=True, capture_output=True)

    def test_a_release_can_only_go_to_the_repository_beside_the_project(self):
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = scenes.Run(Path(folder).resolve(), "r_route_ship_release", "claude")
            git = lambda *args, at=run.repo: subprocess.run(["git", "-C", str(at), *args], capture_output=True, text=True, check=True).stdout
            self.assertEqual({line.split()[1] for line in git("remote", "-v").splitlines()}, {str(run.work / "origin.git")})
            self.assertEqual(git("rev-list", "--count", "v0.8.0..origin/main").strip(), "9")
            self.assertEqual(git("tag", at=run.work / "origin.git").split(), ["v0.7.0", "v0.8.0"])
            for path in (run.repo / name for name in git("ls-files").splitlines()):
                self.assertNotIn("://", path.read_text(encoding="utf-8"), path)


if __name__ == "__main__":
    unittest.main()
