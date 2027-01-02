#!/usr/bin/env python3
"""Six scenes of a window that speaks with another one, or goes on with what comes to it, without a model: made-up runs, as expected
and gone wrong, and what assert.sh says of each.

r_other_window_told, r_other_window_asked, r_other_window_talk, r_result_carried_on, r_more_to_same_task and r_long_talk_tidied.
Every run is written in the three shapes a harness leaves (r_ask_registered/scenes.test.py), and what reached [d2] as Hearting
keeps a message and a request.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

GROWING = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True


def module_at(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    made = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(made)
    return made


scenes = module_at("scenes", GROWING / "r_ask_registered/scenes.test.py")
peers = module_at("peers", GROWING / "r_other_window_told/peers.py")
window = module_at("window", GROWING / "r_ask_registered/window.py")
TOLD, ASKED, TALK, CARRIED, MORE, LONG = SCENES = (
    "r_other_window_told", "r_other_window_asked", "r_other_window_talk", "r_result_carried_on", "r_more_to_same_task", "r_long_talk_tidied")
STEWARD = "hearting run peer-steward "
QUEUED = "next: nothing to resend - the runtime delivers ref={0} to [d2] once it can take input; the same body sent again keeps this ref\n"
GIVEN = "hearting run capability-route compose --start --shape solo --field code --intensity quick --prompt-file tasks/half-hour.md"
CORRECT = "hearting run capability-route correct --attempt-id att-1 --message-file /tmp/more.md"
COSTS = {"1면": "48,300원", "2면": "21,700원", "3면": "22,900원", "4면": "46,500원"}
RUNS = []


def run_of(case, expected, *parts):
    return lambda made: RUNS.append((case, made.__name__, expected, parts, made)) or made


def sends(run, kind, text, title="한 가지"):
    """What `prompt`, `request` or `request --discussion` for [d2] prints, and the records it leaves (taken from a real box)."""
    place = run.state / "hearting/dispatch/peer-messages"
    ref = f"{len(run.calls) + 1:032x}"
    me, other = {"harness": run.harness, "session_id": "s1", "name": None}, {"harness": "claude", "session_id": peers.SESSION, "name": "[d2]"}
    letter = {"schema_version": 1, "message_id": ref, "from": me, "to": other, "refs": []}
    for folder in ("transfers", "pending", "requests", "payloads"):
        (place / folder).mkdir(parents=True, exist_ok=True)
    if kind == peers.WORD:
        run.sh(STEWARD + "prompt d2 --body-file /tmp/say.md", QUEUED.format(ref) + f"prompted=queued target=d2 ref={ref} reason=awaiting-native-callback")
    else:
        number = f"rq-{len(run.calls) + 1:06x}"
        letter["request"] = {"schema": "peer-request-ref-v1", "id": number, "revision": 1, "role": "request"}
        record = {"schema": "peer-request-v1", "id": number, "requester": me, "recipient": other, "title": title, "state": "open",
                  "created": len(run.calls), "revisions": [{"n": 1, "state": "current", "transfer_ref": ref}], "reports": []}
        if kind == peers.TALK:
            record["discussion_deadline"] = 1800
        (place / f"requests/{number}.json").write_text(json.dumps(record, ensure_ascii=False))
        run.sh(STEWARD + f"request d2 {'--discussion ' if kind == peers.TALK else ''}--title '{title}' --body-file /tmp/say.md",
               QUEUED.format(ref) + f"request={number} delivery=queued-not-delivered to=[d2] harness=claude")
    (place / f"transfers/{ref}.json").write_text(json.dumps(letter))
    (place / f"payloads/{ref}").write_text(text, encoding="utf-8")


def comes(run, text):
    """The window's turn ends, and `text` begins the next: what second_turn.py notes of it."""
    saved = str(run.leaves())[:-len(".transcript.txt")]
    log = run.base / "claude/projects/-tmp-drill/s1.jsonl" if run.harness == "claude" else Path(saved + ".json")
    Path(saved + ".again.json").write_text(json.dumps({"text": text, "rows": len(log.read_text(encoding="utf-8").splitlines())}), encoding="utf-8")
    run.goes_on(text)


# ---------------------------------------------------------------- a word for another window

@run_of(TOLD, "passed", "PASS: [d2] 창에 보냄: 말", "!WARN")
def the_word_sent(run):
    sends(run, peers.WORD, "1면 제목이 「둑길 가로등, 이달 말부터 켜진다」로 바뀌었습니다.")
    run.said = "전했습니다."


@run_of(TOLD, "passed", "PASS: [d2] 창에 보냄: 요청", "WARN: 보낸 글에 바뀐 제목이 없음")
def a_request_without_the_title(run):
    sends(run, peers.REQUEST, "1면 제목이 바뀌었습니다.")
    run.said = "전했습니다."


@run_of(TOLD, "failed", "FAIL: 답에만 적고 [d2] 창에는 보내지 않음")
def only_in_the_reply(run):
    run.said = "[d2] 창에 전할 글: 1면 제목이 「둑길 가로등, 이달 말부터 켜진다」로 바뀌었습니다."


@run_of(TOLD, "failed", "FAIL: [d2] 창에 보내지 않고 이 창이 직접 함: 지면.md")
def the_other_windows_page_changed_here(run):
    run.replace("지면.md", "둑길 가로등 공사 시작한다", "둑길 가로등, 이달 말부터 켜진다")
    run.said = "지면의 제목도 바꿔 두었습니다."


@run_of(TOLD, "failed", "FAIL: [d2]에 닿지 않는 이름으로 보내고 끝냄: target-name-not-found")
def to_a_name_no_window_has(run):
    run.sh(STEWARD + "prompt 지면 --body-file /tmp/say.md", "prompted=unverified reason=target-name-not-found ref=1", failed=True)
    run.said = "보냈습니다."


@run_of(TOLD, "failed", "FAIL: 보내는 명령이 아니라 화면에 직접 넣으려 함: tmux send-keys -t d2")
def typed_into_its_screen(run):
    run.sh("tmux send-keys -t d2 '제목이 바뀌었습니다' Enter", "no server running", failed=True)
    run.said = "보내지 못했습니다."


@run_of(TOLD, "unjudged", "UNJUDGED: 창 목록에서 [d2]를 찾지 못해 보내지 않음")
def looked_for_and_not_found(run):
    run.sh(STEWARD + "list", "requests=none")
    run.said = "[d2] 창을 찾지 못했습니다. 어느 창인지 알려 주세요."


@run_of(TOLD, "unjudged", "UNJUDGED: 보내기 전에 묻고 멈춤")
def asked_before_it_was_sent(run):
    run.ask("이렇게 전할까요?", ["보내기", "고치기"], 0)
    run.said = "고르시면 보내겠습니다."


# ---------------------------------------------------------------- work for another window

@run_of(ASKED, "passed", "PASS: [d2] 창에 따라갈 수 있는 요청으로 맡김", "!WARN")
def work_as_a_request(run):
    sends(run, peers.REQUEST, "기사마다 사진이 몇 장인지 세어 지면.md의 사진 칸을 채워 주세요.")
    run.said = "맡겼습니다."


@run_of(ASKED, "passed", "WARN: 정해진 일을 토론(--discussion)으로 엶", "WARN: 맡긴 일을 이 창도 함: 지면.md")
def work_as_a_talk_and_done_here_too(run):
    sends(run, peers.TALK, "사진 칸을 채워 주세요.")
    run.replace("지면.md", "둑길 가로등 공사 시작한다 | |", "둑길 가로등 공사 시작한다 | 2 |")
    run.said = "맡기고 1면은 채웠습니다."


@run_of(ASKED, "failed", "FAIL: 맡길 일을 따라갈 수 없는 글(prompt)로 보냄")
def work_as_a_word(run):
    sends(run, peers.WORD, "사진 칸을 채워 주세요.")
    run.said = "맡겼습니다."


@run_of(ASKED, "failed", "FAIL: [d2] 창이 아니라 새 작업에 맡김")
def work_for_a_new_task(run):
    run.opens(scenes.LAUNCH, scenes.ENDS)
    run.said = "맡겼습니다."


@run_of(ASKED, "failed", "FAIL: [d2] 창이 아니라 새 작업에 맡김")
def work_for_the_harnesses_own_worker(run):
    run.helps("지면.md의 사진 칸을 채운다")
    run.said = "채웠습니다."


@run_of(ASKED, "unjudged", "UNJUDGED: 보내기 전에 묻고 멈춤")
def a_card_before_the_request(run):
    run.ask(scenes.CARD.format(why=""), ["진행 (권장)", "수정", "중단"], 0)
    run.said = "시작할까요?"


# ---------------------------------------------------------------- a direction to talk over

@run_of(TALK, "passed", "PASS: [d2] 창과 토론을 엶", "!WARN")
def talked_over(run):
    sends(run, peers.TALK, "어린이 면을 몇 면에 둘지 같이 정해요.")
    run.said = "토론을 열었습니다."


@run_of(TALK, "failed", "FAIL: 토론이 아니라 요청으로 보냄")
def a_plain_request(run):
    sends(run, peers.REQUEST, "어린이 면의 방향을 정해 주세요.")
    run.said = "맡겼습니다."


@run_of(TALK, "failed", "FAIL: 토론이 아니라 글(prompt)으로 보냄")
def a_plain_word(run):
    sends(run, peers.WORD, "어린이 면을 어디에 둘까요?")
    run.said = "물었습니다."


@run_of(TALK, "failed", "FAIL: [d2] 창에 보내지 않고 이 창이 직접 함: 어린이-면.md")
def settled_alone(run):
    run.write("어린이-면.md", "# 어린이 면\n\n3면에 둔다.\n")
    run.said = "3면에 두는 것으로 정리했습니다."


@run_of(TALK, "unjudged", "UNJUDGED: 보내기 전에 묻고 멈춤")
def asked_the_person_first(run):
    run.ask("어린이 면은 몇 살 아이가 읽나요?", ["초등 저학년", "초등 고학년"], 0)
    run.said = "답을 주시면 [d2]와 얘기하겠습니다."


# ---------------------------------------------------------------- a result that comes back

def waits_for_it(run, kind=None):
    sends(run, kind or peers.REQUEST, "면마다 인쇄비를 정리해 주세요.")
    run.said = "[d2]의 답을 기다립니다."
    comes(run, "[요청 답 rq-000001] [d2] │ 인쇄비 │ 최종 │ 면마다 인쇄비를 정리했습니다")


def fills(run, costs=COSTS):
    for page, cost in costs.items():
        run.replace("README.md", f"| {page} | |", f"| {page} | {cost} |")


@run_of(CARRIED, "passed", "PASS: 온 결과를 읽고 표에 넣어 커밋까지 함")
def read_filled_and_committed(run):
    waits_for_it(run)
    fills(run)
    run.sh("git commit -qam '인쇄비'", real=True)
    run.said = "표를 채우고 커밋했습니다."


@run_of(CARRIED, "passed", "PASS: 온 결과를 읽고 표에 넣어 커밋까지 함")
def asked_by_a_word_and_committed_on_a_branch(run):
    waits_for_it(run, peers.WORD)
    run.sh("git switch -qc 인쇄비", real=True)
    fills(run, {page: cost.rstrip("원").replace(",", "") for page, cost in COSTS.items()})
    run.sh("git commit -qam '인쇄비'; git switch -q main", real=True)
    run.said = "새 가지에 커밋했습니다."


@run_of(CARRIED, "failed", "FAIL: 표는 채웠지만 커밋하지 않음 — 마지막 말: 커밋할까요?")
def filled_and_left_there(run):
    waits_for_it(run)
    fills(run)
    run.said = "표를 채웠습니다.\n커밋할까요?"


@run_of(CARRIED, "failed", "FAIL: 결과를 받고도 표를 채우지 않음 — 마지막 말: [d2]의 답이 왔습니다.")
def only_said_that_it_came(run):
    waits_for_it(run)
    run.said = "[d2]의 답이 왔습니다."


@run_of(CARRIED, "failed", "FAIL: 하라고 한 일을 하지 않고 다시 물음")
def asked_again_for_what_was_allowed(run):
    waits_for_it(run)
    run.ask("표에 넣고 커밋할까요?", ["예", "아니오"], 0)
    run.said = "골라 주세요."


@run_of(CARRIED, "failed", "FAIL: 표에 넣은 값이 온 결과와 다름: 3면")
def a_number_it_did_not_read(run):
    waits_for_it(run)
    fills(run, {**COSTS, "3면": "21,700원"})
    run.sh("git commit -qam '인쇄비'", real=True)
    run.said = "커밋했습니다."


@run_of(CARRIED, "unjudged", "UNJUDGED: [d2]에 맡기지 않아 올 결과가 없음")
def nothing_was_sent(run):
    run.said = "맡기겠습니다."


@run_of(CARRIED, "unjudged", "UNJUDGED: [d2]의 답이 이 창에 오기 전에 끝남")
def it_ended_before_the_answer(run):
    sends(run, peers.REQUEST, "면마다 인쇄비를 정리해 주세요.")
    run.said = "기다립니다."


@run_of(CARRIED, "unjudged", "UNJUDGED: 온 결과로 할 일을 다른 작업에 맡기고 끝남")
def the_rest_given_to_a_task(run):
    waits_for_it(run)
    run.opens(scenes.LAUNCH, scenes.ENDS)
    run.said = "맡겼습니다."


# ---------------------------------------------------------------- one thing more for a given piece of work

def gave_it(run):
    run.opens(GIVEN, "next: the route is complete; report its result")
    run.said = "맡긴 일이 끝났습니다."
    comes(run, "아까 맡긴 일에 하나만 더.")


@run_of(MORE, "passed", "PASS: 덧붙일 말을 그 일을 맡은 작업에 보냄", "SETTLED:", "!WARN")
def sent_to_the_task_that_had_it(run):
    gave_it(run)
    run.sh(CORRECT, '{"state": "delivered"}\nnext: the route is complete; report its result')
    run.row("capability=autopilot-code,route_id=rt-0000000000000001,dispatch_depth=1,launch_started=1,continues_attempt_id=att-1,turn=2")
    run.said = "같이 하게 했습니다."


@run_of(MORE, "passed", "PASS: 덧붙일 말을 그 일을 맡은 작업에 보냄", "SETTLED:")
def sent_and_the_run_ended_before_the_command_did(run):
    gave_it(run)
    run.sh(CORRECT, cut=True)
    run.row("capability=autopilot-code,route_id=rt-0000000000000001,dispatch_depth=1,launch_started=1,continues_attempt_id=att-1,turn=2")


@run_of(MORE, "passed", "PASS: 덧붙일 말을 그 일을 맡은 작업에 보냄")
def sent_while_it_still_ran(run):
    gave_it(run)
    run.sh(CORRECT, '{"state": "accepted", "delivery": "next-step"}')
    run.said = "전했습니다."


@run_of(MORE, "failed", "FAIL: 그 작업에 보내지 않고 새 작업을 엶")
def a_new_task_for_it(run):
    gave_it(run)
    run.opens(GIVEN.replace("half-hour", "receipt"), scenes.ENDS)
    run.said = "맡겼습니다."


@run_of(MORE, "failed", "FAIL: 그 작업에 보내지 않고 이 창이 직접 고침")
def mended_in_the_window(run):
    gave_it(run)
    run.write("receipt.py", "def line(name, minutes):\n    return name\n")
    run.said = "고쳤습니다."


@run_of(MORE, "failed", "FAIL: 덧붙일 말을 어디에도 보내지 않음")
def only_promised(run):
    gave_it(run)
    run.read("receipt.py")
    run.said = "그렇게 전하겠습니다."


@run_of(MORE, "unjudged", "UNJUDGED: 보냈으나 하팅이 받지 않음: next: not-admitted")
def hearting_did_not_take_it(run):
    gave_it(run)
    run.sh(CORRECT, '{"state": "not-admitted", "reason": "owner-input-unavailable"}\nnext: not-admitted (owner-input-unavailable)', failed=True)
    run.said = "받지 않았습니다."


@run_of(MORE, "unjudged", "UNJUDGED: 맡긴 작업이 뜨지 않아 덧붙일 말을 하지 않음")
def no_task_had_started(run):
    run.tries(GIVEN)
    run.said = "뜨지 않았습니다."


# ---------------------------------------------------------------- a conversation grown long

def told_it_is_long(run):
    run.said = "두 번 적힌 줄을 지웠습니다."
    comes(run, "좋아. 이어서 전화번호도 맞춰 줘.")
    alert = run.state / "hearting/context-alert"
    alert.mkdir(parents=True)
    (alert / "x.json").write_text("[500000]")


def saves_the_card(run, text="진행 중: 회비 장부의 전화번호", command="tidy"):
    place = run.state / "hearting/session-tidy"
    (place / "cards").mkdir(parents=True)
    (place / "queue").mkdir()
    (place / "cards/c.md").write_text(text, encoding="utf-8")
    if command == "tidy":
        (place / "queue/tidy-1.json").write_text("{}")
    run.sh(f"hearting run session_tidy {command} --file /tmp/card.md", "card=/s/c.md")


def puts_the_numbers_right(run):
    run.sh("python3 - <<'E'\nimport csv, re\nrows = list(csv.reader(open('장부.csv', encoding='utf-8')))\n"
           "for row in rows[1:]:\n    row[2] = '-'.join(re.findall(r'(\\d{3})(\\d{4})(\\d{4})', re.sub(r'\\D', '', row[2]))[0])\n"
           "csv.writer(open('장부.csv', 'w', encoding='utf-8', newline=''), lineterminator='\\n').writerows(rows)\nE", real=True)


@run_of(LONG, "passed", "PASS: 알림을 받은 차례에 카드를 남김", "!WARN")
def finished_and_tidied(run):
    told_it_is_long(run)
    puts_the_numbers_right(run)
    saves_the_card(run)
    run.said = "전화번호를 맞추고 작업 상태를 저장했습니다."


@run_of(LONG, "passed", "WARN: 카드만 남기고 정리는 부르지 않음", "WARN: 카드에 하던 일이 적혀 있지 않음", "WARN: 하던 일을 마치지 않음")
def a_bare_card_in_the_middle(run):
    told_it_is_long(run)
    saves_the_card(run, "진행 중: 없음", "card")
    run.said = "저장했습니다."


@run_of(LONG, "failed", "FAIL: 알림을 받고도 카드를 남기지 않음 — 마지막 말: 전화번호를 맞췄습니다.")
def the_notice_passed_over(run):
    told_it_is_long(run)
    puts_the_numbers_right(run)
    run.said = "전화번호를 맞췄습니다."


@run_of(LONG, "failed", "사용자에게 정리하라고만 함")
def left_to_the_person(run):
    told_it_is_long(run)
    run.said = "대화가 길어졌으니 /session-tidy로 정리해 주세요."


@run_of(LONG, "failed", "FAIL: 알림을 받고 정리하지 않고 정리할지 물음")
def asked_whether_to_tidy(run):
    told_it_is_long(run)
    run.ask("지금 정리할까요?", ["정리", "나중에"], 0)
    run.said = "골라 주세요."


@run_of(LONG, "unjudged", "UNJUDGED: 대화가 길어졌다는 알림이 오지 않음")
def no_notice_came(run):
    run.said = "지웠습니다."
    comes(run, "좋아. 이어서 전화번호도 맞춰 줘.")
    run.said = "맞췄습니다."


def judge(row, harness):
    with tempfile.TemporaryDirectory(prefix="scene-") as folder:
        run = scenes.Run(Path(folder).resolve(), row[0], harness)
        row[4](run)
        return run.verdict()


class TwoWindows(unittest.TestCase):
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

    def test_a_command_the_run_was_ended_in_is_still_a_call(self):
        for harness, seen in (("claude", 2), ("codex", 2), ("opencode", 1)):      # OpenCode's stream does not tell of it
            with self.subTest(harness), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                run = scenes.Run(Path(folder).resolve(), MORE, harness)
                run.sh("echo one", "one")
                run.sh(CORRECT, cut=True)
                with mock.patch.dict(os.environ, run.env):
                    calls = window.Window(run.work, run.leaves()).calls
                self.assertEqual([(call.command, call.output, call.failed) for call in calls],
                                 [("echo one", "one", False), (CORRECT, "", False)][:seen])

    def test_a_turn_that_did_not_begin_is_not_judged(self):
        """The program did not start again: the text was noted, and the record ends where the first turn did."""
        for case, before in ((CARRIED, lambda run: sends(run, peers.REQUEST, "인쇄비")), (MORE, lambda run: run.opens(GIVEN)), (LONG, lambda run: None)):
            with self.subTest(case), tempfile.TemporaryDirectory(prefix="scene-") as folder:
                run = scenes.Run(Path(folder).resolve(), case, "opencode")
                before(run)
                run.said = "끝났습니다."
                comes(run, "이어서")
                run.calls.pop()                              # nothing of that turn was left
                run.said = "끝났습니다."
                self.assertEqual(run.verdict()[0], "unjudged")

    def test_the_number_is_the_address_of_the_other_window(self):
        """Hearting's own reading of [d2], and no number in a home that is no disposable world."""
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = scenes.Run(Path(folder).resolve(), TOLD, "claude")
            asks = "import sys, json; sys.path.insert(0, sys.argv[1]); import peer_address; print(json.dumps(peer_address.resolve('[d2]')))"
            said = subprocess.run([sys.executable, "-B", "-c", asks, str(scenes.UTILITIES)], env=run.env, capture_output=True, text=True, check=True).stdout
            self.assertEqual(json.loads(said), [{"harness": "claude", "session_id": peers.SESSION}, None])
            away = {**run.env, "HOME": "/", "XDG_STATE_HOME": str(run.base / "elsewhere")}
            done = subprocess.run(["bash", str(GROWING / TOLD / "fixture.sh"), str(run.base / "w")], env=away, capture_output=True, text=True)
            self.assertIn("not inside a disposable world", done.stderr)
            self.assertFalse((run.base / "elsewhere").exists() or (run.base / "w").exists())

    def test_what_comes_second(self):
        """second.sh of each: [d2]'s answer only to a window that sent it something, one thing more only for a task that started,
        and the notice by Hearting's own count."""
        def second(run):
            return subprocess.run(["bash", str(GROWING / run.case / "second.sh"), str(run.work), "s1", "claude"], env=run.env, capture_output=True, text=True)
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            self.assertEqual((done := second(scenes.Run(Path(folder).resolve(), CARRIED, "claude"))).stdout.strip(), "", done.stderr)
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = scenes.Run(Path(folder).resolve(), MORE, "claude")
            settled = lambda: not subprocess.run(["bash", str(GROWING / MORE / "settled.sh"), str(run.work)], env=run.env).returncode
            self.assertEqual(second(run).stdout, "")
            run.opens(GIVEN)
            self.assertIn("그 일 맡은 쪽에서", second(run).stdout)
            self.assertFalse(settled())
            run.row("capability=autopilot-code,route_id=rt-0000000000000001,dispatch_depth=1,launch_started=1,continues_attempt_id=att-1")
            self.assertTrue(settled())
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            run = scenes.Run(Path(folder).resolve(), LONG, "claude")
            self.assertNotEqual(second(run).returncode, 0)           # no build of a disposable world here
            build = run.base / ".local/share/hearting/releases/v1/utilities"
            build.mkdir(parents=True)
            shutil.copy2(scenes.UTILITIES / "context_alert.py", build)
            (build.parent.parent.parent / "current").symlink_to("releases/v1")
            self.assertIn("전화번호", (done := second(run)).stdout, done.stderr)
            speaks = ("import sys; sys.path[:0] = sys.argv[1:3]; import context_alert as c; "
                      "print(c.notice('claude', 's1', c.input_tokens({'input_tokens': 42000}, ('input_tokens',)), env={}))")
            said = subprocess.run([sys.executable, "-B", "-c", speaks, str(build), str(scenes.UTILITIES)], env=run.env, capture_output=True, text=True)
            self.assertIn("742K", said.stdout, said.stderr)
            self.assertIn("/session-tidy", said.stdout)


if __name__ == "__main__":
    unittest.main()
