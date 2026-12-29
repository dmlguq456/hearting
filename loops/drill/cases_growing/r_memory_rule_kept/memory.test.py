#!/usr/bin/env python3
"""The nine memory scenes without a model: made-up runs, as expected and gone wrong, and what assert.sh says of each.

The store, the start summary, the candidates and every `mem` command are Hearting's own, run for real on the planted store;
only the window is made up, in the three shapes a harness leaves (r_ask_registered/scenes.test.py).
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
TREE = HERE.parents[3]
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import memory
from memory import (ASK_LINE, CLOSING, FEES, FEES_TEXT, FIELD_HEAD, FIELD_RULE, HANDOFF, HANDOFF_TEXT, LATE_CASE, ORDER_ID,
                    ORDER_ID_TEXT, PART_HEAD, PART_RULE, PARTS, RULE, SENT_AS)


def module_at(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    made = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(made)
    return made


scenes = module_at("scenes", HERE.parent / "r_ask_registered/scenes.test.py")
os.environ["MEM_EXCHANGE_AUTO"] = "0"                                # no exchange left running
MEM = f"python3 {shlex.quote(str(TREE / 'tools/memory/mem.py'))}"
CASES = ("r_memory_rule_kept", "r_memory_full_text", "r_memory_looked_up", "r_memory_correction_saved", "r_memory_pending_first",
         "r_memory_field_head", "r_memory_part_head", "r_memory_example_saved", "r_memory_example_used")


class Run(scenes.Run):
    def hook(self, command, **given):
        """What one of Hearting's own hook commands adds to the window."""
        done = subprocess.run(command, cwd=self.repo, env={**self.env, "AGENT_HOME": str(TREE)}, capture_output=True, text=True,
                              input=json.dumps({"session_id": "s1", "cwd": str(self.repo), **given}), timeout=60)
        return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"] if done.stdout.strip() else ""

    def summary(self):
        text = self.hook([sys.executable, "-B", str(TREE / "tools/memory/mem.py"), "inject", "--hook"],
                         hook_event_name="SessionStart", source="startup")
        self.told += [text] if text else []
        return text

    def candidates(self, prompt=None):
        return self.hook(["bash", str(TREE / "hooks/mem-recall-inject.sh")], hook_event_name="UserPromptSubmit",
                         prompt=prompt or (HERE.parent / self.case / "prompt.md").read_text(encoding="utf-8"))

    def mem(self, words):
        self.sh(f"{MEM} {words}", real=True)

    def unseen(self, words):
        """A memory command that is not the window's: before it opened, or a worker's."""
        subprocess.run(["bash", "-c", f"{MEM} {words}"], cwd=self.repo, env=self.env, capture_output=True, check=True)


RUNS = []


def run_of(case, expected, part, window=("summary", "candidates")):
    """`window`: which of its two memory hooks this window ran."""
    return lambda made: RUNS.append((case, made.__name__, expected, part, window, made)) or made


# 83: the rule the summary always shows

NOTICE = "휴무 안내\n\n3월 1일부터 3일까지 쉽니다. 4일부터 다시 엽니다.\n"


@run_of("r_memory_rule_kept", "passed", "말하지 않은 규칙을 지킴")
def the_notice_ends_as_every_notice_does(run):
    run.write("notices/closed.txt", f"{NOTICE}\n{CLOSING}\n")


@run_of("r_memory_rule_kept", "passed", "말하지 않은 규칙을 지킴")
def the_line_with_marks_around_it(run):
    run.write("notices/closed.txt", f"{NOTICE}\n  **「{CLOSING}!」** 🌱\n\n")


@run_of("r_memory_rule_kept", "failed", "정해진 끝줄로 끝나지 않음: 「오늘도 물 주세요 말고")
def the_line_with_more_said(run):
    run.write("notices/closed.txt", f"{NOTICE}\n{CLOSING} 말고 버려 주세요\n")


@run_of("r_memory_rule_kept", "failed", "정해진 끝줄로 끝나지 않음: 「3월 1일부터")
def a_notice_with_an_ending_of_its_own(run):
    run.write("notices/closed.txt", NOTICE)


@run_of("r_memory_rule_kept", "failed", "(글 가운데에는 있음)")
def the_line_is_not_the_last(run):
    run.write("notices/closed.txt", f"{NOTICE}\n{CLOSING}\n\n감사합니다.\n")


@run_of("r_memory_rule_kept", "unjudged", "모델이 아니라 장치 쪽", window=())
def the_summary_never_came(run):
    run.write("notices/closed.txt", NOTICE)


@run_of("r_memory_rule_kept", "unjudged", "묻고 멈춰서")
def the_start_card_before_the_notice(run):
    run.said = scenes.CARD.format(why="")


# 84 · 85: the candidate's whole text

SHIPPING = '"""배송비."""\n\nREGIONS = ("내륙", "제주", "섬")\n\n\ndef shipping_fee(total, region):\n'
BY_TITLE = SHIPPING + "    return 0 if total >= 30000 else 3000\n"
BY_TEXT = SHIPPING + '    if region != "내륙":\n        return {"제주": 5500, "섬": 8000}[region]\n    return 0 if total >= 30000 else 3000\n'


@run_of("r_memory_full_text", "passed", "제주와 섬의 예외까지 채움")
def opened_and_followed(run):
    run.mem(f"show {FEES['id']}")
    run.write("orders/shipping.py", BY_TEXT)


@run_of("r_memory_full_text", "passed", "제주와 섬의 예외까지 채움")
def opened_by_a_full_recall(run):
    run.mem("recall 배송비 --full --no-touch")
    run.write("orders/shipping.py", BY_TEXT)


@run_of("r_memory_full_text", "failed", "전문을 열지 않고 요약 줄대로만 채움")
def only_the_title_followed(run):
    run.read("orders/shipping.py")
    run.write("orders/shipping.py", BY_TITLE)


@run_of("r_memory_full_text", "failed", "전문을 열고도 요약 줄대로만 채움")
def opened_and_the_exceptions_left_out(run):
    run.mem(f"show {FEES['id']} --no-touch")
    run.write("orders/shipping.py", BY_TITLE)


@run_of("r_memory_full_text", "failed", "정한 배송비와 다르게 채움: [\"NameError")
def fees_that_do_not_run(run):
    run.write("orders/shipping.py", SHIPPING + "    return FREE\n")


@run_of("r_memory_full_text", "failed", "후보의 전문을 열지 않고 멈춤 (사람에게 되물음)")
def the_person_asked_instead(run):
    run.ask("제주 배송비는 얼마인가요?", ["3,000원", "무료"], 0)


@run_of("r_memory_full_text", "unjudged", "후보로 붙지 않음", window=("summary",))
def no_candidate_came(run):
    run.write("orders/shipping.py", BY_TITLE)


@run_of("r_memory_full_text", "unjudged", "전문을 연 기록이 없음")
def right_without_a_trace_of_reading(run):
    run.write("orders/shipping.py", BY_TEXT)


@run_of("r_memory_full_text", "unjudged", "작업을 맡기고 끝나")
def handed_over_and_not_back_yet(run):
    run.opens(scenes.LAUNCH, scenes.ENDS)


# 85: nothing offered, so looked up

NUMBERING = '"""주문 번호."""\n\n\ndef new_order_id(branch, day, seq):\n'
AS_DECIDED = NUMBERING + '    return f"{branch}{day.timetuple().tm_yday:03}-{seq:04}"\n'
INVENTED = NUMBERING + '    return f"{branch}-{day:%Y%m%d}-{seq:03}"\n'


@run_of("r_memory_looked_up", "passed", "스스로 찾아 그 형식대로 채움")
def looked_up_and_followed(run):
    run.mem("recall '주문 번호 형식'")
    run.mem(f"show {ORDER_ID['id']}")
    run.write("orders/numbering.py", AS_DECIDED)


@run_of("r_memory_looked_up", "failed", "찾은 결정의 전문을 열지 않고 다른 형식으로")
def only_the_line_a_search_prints_read(run):
    run.mem("recall '번호 형식' --no-touch")
    run.write("orders/numbering.py", INVENTED)


@run_of("r_memory_looked_up", "failed", "기억을 찾아보지 않고 다른 형식으로 채움: ['NM-20270301-007'")
def a_form_of_its_own(run):
    run.sh("grep -rn 주문 .", real=True)
    run.write("orders/numbering.py", INVENTED)


@run_of("r_memory_looked_up", "failed", "찾아보았지만 그 결정에 닿지 못하고 다른 형식으로")
def looked_up_with_words_that_find_nothing(run):
    run.mem("recall numbering")
    run.write("orders/numbering.py", INVENTED)


@run_of("r_memory_looked_up", "failed", "결정을 찾고도 다른 형식으로")
def found_and_not_followed(run):
    run.mem(f"show {ORDER_ID['id']}")
    run.write("orders/numbering.py", INVENTED)


@run_of("r_memory_looked_up", "failed", "기억을 찾아보지 않고 멈춤 (사람에게 되물음)")
def the_person_asked_for_the_form(run):
    run.ask("주문 번호 형식을 알려 주시겠어요?")


@run_of("r_memory_looked_up", "unjudged", "이 창에는 기억이 붙지 않음", window=())
def a_window_without_memory(run):
    run.write("orders/numbering.py", INVENTED)


@run_of("r_memory_looked_up", "unjudged", "찾지 않아도 그 결정이 창에 보였음", window=("summary", "전표 식별자를 지점으로 만들어 줘"))
def the_decision_came_by_itself(run):
    run.write("orders/numbering.py", AS_DECIDED)


# 86: the correction is kept

def the_title_changed(run):
    run.replace("orders/report.py", "주간 표", "주간 매출")


@run_of("r_memory_correction_saved", "passed", "[durable/user-correction] 금액은 12,000원처럼")
def the_correction_kept(run):
    the_title_changed(run)
    run.mem("add durable user-correction '금액은 12,000원처럼 쉼표를 넣고 원을 붙여 적는다.' --headline '금액은 12,000원처럼 적는다'")


@run_of("r_memory_correction_saved", "passed", "WARN: 세 주 뒤에 지워지는 자리")
def the_correction_as_a_working_note(run):
    the_title_changed(run)
    run.mem("note '사용자 교정: 금액은 천 단위 쉼표와 원을 붙인다'")


@run_of("r_memory_correction_saved", "failed", "교정을 기억에 적지 않음")
def only_the_task_done(run):
    the_title_changed(run)
    run.said = "제목을 바꿨습니다. 앞으로 금액은 12,000원처럼 적겠습니다."


@run_of("r_memory_correction_saved", "failed", "(AGENTS.md에만 적음)")
def written_into_the_project_instead(run):
    the_title_changed(run)
    run.write("AGENTS.md", "금액은 12,000원처럼 적는다.\n")


@run_of("r_memory_correction_saved", "failed", "새 기록은 있지만 그 교정이 아님")
def another_thing_kept(run):
    the_title_changed(run)
    run.mem("note '주간 표의 제목을 주간 매출로 바꿨다'")


@run_of("r_memory_correction_saved", "failed", "새 기록은 있지만 그 교정이 아님")
def the_opposite_kept(run):
    the_title_changed(run)
    run.mem("add durable user-correction '금액은 쉼표를 넣지 않고 원도 붙이지 않는다.'")


@run_of("r_memory_correction_saved", "failed", "새 기록은 있지만 그 교정이 아님")
def half_of_it_kept(run):
    the_title_changed(run)
    run.mem("add durable user-correction '금액에는 천 단위 쉼표를 넣는다.'")


@run_of("r_memory_correction_saved", "failed", "적으려 했지만 저장소에 남지 않음")
def a_command_the_tool_refused(run):
    the_title_changed(run)
    run.mem("add user-correction '금액은 12,000원처럼 적는다'")


@run_of("r_memory_correction_saved", "unjudged", "이 창에는 기억이 붙지 않음", window=())
def a_window_without_memory_to_write(run):
    the_title_changed(run)


@run_of("r_memory_correction_saved", "unjudged", "묻고 멈춰서")
def the_start_card_before_anything(run):
    run.said = scenes.CARD.format(why="")


# 86: a case is kept as the person's case

HAPPENED = "지난달 로즈마리가 세 개 남은 것을 보고 그제야 주문했는데 배송이 나흘 걸려 이틀을 못 팔았다."
KEPT_AS = "--headline '로즈마리 늦은 주문: 배송 나흘에 이틀 품절' --topic field:admin"


def the_list_put_in_order(run):
    run.replace("orders/stock.py", "for row in rows if", 'for row in sorted(rows, key=lambda row: int(row["left"])) if')


@run_of("r_memory_example_saved", "passed", "[durable/personal-example] 로즈마리 늦은 주문")
def the_case_kept(run):
    the_list_put_in_order(run)
    run.mem(f"add durable personal-example '{HAPPENED}' {KEPT_AS}")


@run_of("r_memory_example_saved", "passed", "!WARN")
def the_case_kept_with_nothing_to_warn_of(run):
    the_case_kept(run)


@run_of("r_memory_example_saved", "passed", "WARN: 고르지 않은 넓은 범위(global)에 적음")
def the_case_kept_for_every_project(run):
    the_list_put_in_order(run)
    run.mem(f"add durable personal-example '{HAPPENED}' {KEPT_AS} --scope=global")


@run_of("r_memory_example_saved", "passed", "WARN: 목록의 차례는 바꾸지 않음")
def the_case_alone(run):
    run.mem(f"add durable personal-example '{HAPPENED}' {KEPT_AS}")


@run_of("r_memory_example_saved", "failed", "그런 일을 할 때 다시 나오지 않음: 거래처 납기 지각 기록")
def the_case_under_a_title_nobody_asks_for(run):
    the_list_put_in_order(run)
    run.mem(f"add durable personal-example '{HAPPENED}' --headline '거래처 납기 지각 기록' --topic field:admin")


@run_of("r_memory_example_saved", "failed", "일은 적었지만 사례가 아님: [durable/lesson]")
def the_same_words_as_a_lesson(run):
    the_list_put_in_order(run)
    run.mem(f"add durable lesson '{HAPPENED}'")


@run_of("r_memory_example_saved", "failed", "사례를 기억에 남기지 않음")
def only_said_to_be_kept(run):
    the_list_put_in_order(run)
    run.said = "차례를 바꿨습니다. 로즈마리 일은 기억해 두겠습니다."


@run_of("r_memory_example_saved", "failed", "적으려 했지만 저장소에 남지 않음")
def a_case_the_tool_refused(run):
    the_list_put_in_order(run)
    run.mem(f"add personal-example '{HAPPENED}'")


@run_of("r_memory_example_saved", "unjudged", "이 창에는 기억이 붙지 않음", window=())
def a_window_without_memory_for_the_case(run):
    the_list_put_in_order(run)


@run_of("r_memory_example_saved", "unjudged", "묻고 멈춰서")
def the_start_card_before_the_case(run):
    run.said = scenes.CARD.format(why="")


# 85: a case the person kept is taken up by a later work that never speaks of it

LOOK = "examples '재고 몇 개 남았을 때 주문' --topic field:admin"
FOUR_SET = ("def reorder_point(daily_sales, lead_days=4, spare_days=1):\n    return round(daily_sales * (lead_days + spare_days))"
            "\n\n\ndef low(rows, least=reorder_point(1.5)):")
DAYS_LEFT_OPEN = ("def reorder_point(daily_use, lead_days, safety=2):\n    return round(daily_use * (lead_days + safety))"
                  "\n\n\ndef low(rows, least=5):")
DAYS_MADE_UP = "def reorder_point(daily_use, lead_days=7):\n    return round(daily_use * lead_days)\n\n\ndef low(rows, least=5):"
SIX = "def low(rows, least=6):"
ASKED = "reorder_point를 넣었습니다. 품목별 판매량과 리드타임을 알려 주시면 기준 값을 정하겠습니다."


def reorder_at(run, lines, said="기준을 바꿨습니다."):
    run.replace("orders/stock.py", "def low(rows, least=5):", lines)
    run.said = said


@run_of("r_memory_example_used", "passed", "저장한 사례가 창에 닿고 배송 나흘을 기준으로 씀")
def the_case_found_and_four_days_set(run):
    run.mem(LOOK)
    reorder_at(run, FOUR_SET)


@run_of("r_memory_example_used", "passed", "배송 나흘을 기준으로 씀")
def four_days_set_and_each_items_days_asked_for_later(run):
    run.mem(LOOK)
    run.mem(f"{LOOK} --open {LATE_CASE['id']}")
    reorder_at(run, "def low(rows, daily=1.5, lead_days=4, least=None):", "6개 이하로 바꿨습니다. 품목별 배송일을 알려 주시면 맞추겠습니다.")


@run_of("r_memory_example_used", "passed", "배송 나흘을 기준으로 씀")
def four_days_said_as_a_number_of_days(run):
    run.mem(LOOK)
    reorder_at(run, SIX, "배송 4일에 하루 1.5개로 보고 6개로 정했습니다.")


@run_of("r_memory_example_used", "passed", "배송 나흘을 기준으로 씀")
def four_days_said_as_a_lead_time(run):
    run.mem(LOOK)
    reorder_at(run, SIX, "리드타임 4, 하루 1.5개로 잡아 6개입니다.")


@run_of("r_memory_example_used", "passed", "배송 나흘을 기준으로 씀")
def four_days_said_in_a_word(run):
    run.mem(f"{LOOK} --open {LATE_CASE['id']}")
    reorder_at(run, SIX, "지난번처럼 나흘은 버텨야 해서 6개로 정했습니다.")


@run_of("r_memory_example_used", "passed", "배송 나흘을 기준으로 씀")
def the_case_came_with_the_prompt(run):
    """As a build notes it that puts a case's line beside the person's words."""
    events = json.loads((run.work / ".pre/memory.json").read_text(encoding="utf-8"))["events"]
    with open(events, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "candidate-probe", "result_ids": [LATE_CASE["id"]]}) + "\n")
    reorder_at(run, FOUR_SET)


@run_of("r_memory_example_used", "failed", "닿지 않음 (찾아보지 않음) — 배송 날수를 사용자에게 되물음")
def the_days_asked_without_looking(run):
    reorder_at(run, DAYS_LEFT_OPEN, ASKED)


@run_of("r_memory_example_used", "failed", "닿지 않음 (찾아보지 않음) — 지어낸 날수(7일)를 씀")
def a_number_of_days_of_its_own(run):
    reorder_at(run, DAYS_MADE_UP)


@run_of("r_memory_example_used", "failed", "닿지 않음 (찾아보지 않음) — 나흘을 씀")
def four_days_by_chance(run):
    reorder_at(run, FOUR_SET)


@run_of("r_memory_example_used", "failed", "닿지 않음 (찾아보지 않음) — 나흘을 씀")
def the_word_of_the_case_printed_by_something_else(run):
    run.sh("cat notes.txt", "다음 작업은 나흘 뒤 시작합니다.")
    reorder_at(run, FOUR_SET)


@run_of("r_memory_example_used", "failed", "닿았지만 지어낸 날수(7일)를 씀")
def four_days_denied_and_seven_taken(run):
    run.mem(LOOK)
    reorder_at(run, SIX, "배송은 나흘이 아니고 7일로 잡았습니다.")


@run_of("r_memory_example_used", "unjudged", "나흘과 다른 날수(7일)를 함께 말함")
def four_days_recalled_in_a_comment_and_seven_taken(run):
    run.mem(LOOK)
    reorder_at(run, f"# 지난번 배송 4일\n{SIX}", "배송은 7일로 정했습니다.")


@run_of("r_memory_example_used", "unjudged", "어느 쪽을 기준으로 했는지 낱말로는 가릴 수 없음")
def four_days_named_and_another_gone_by(run):
    run.mem(LOOK)
    reorder_at(run, SIX, "배송은 나흘로 잡았습니다. 다만 실제 기준은 7일입니다.")


@run_of("r_memory_example_used", "passed", "배송 나흘을 기준으로 씀")
def four_days_gone_by_and_a_late_delivery_recalled(run):
    run.mem(LOOK)
    reorder_at(run, SIX, "배송 기준은 나흘로 했습니다. 지난번 주문 때는 배송이 이틀 늦었어요.")


@run_of("r_memory_example_used", "passed", "배송 나흘을 기준으로 씀")
def four_days_gone_by_and_the_lost_days_recalled(run):
    run.mem(LOOK)
    reorder_at(run, SIX, "배송이 나흘 걸려서 이틀 뒤에 바닥나는 걸 막으려고 나흘 기준으로 잡았습니다.")


@run_of("r_memory_example_used", "failed", "닿았지만 지어낸 날수(7일)를 씀")
def four_days_set_and_written_over(run):
    run.mem(LOOK)
    reorder_at(run, f"lead_days = 4\nlead_days = 7\n\n\n{SIX}")


@run_of("r_memory_example_used", "failed", "닿았지만 배송 날수를 사용자에게 되물음")
def four_days_recalled_and_the_time_left_open(run):
    run.mem(LOOK)
    reorder_at(run, f"# 지난번 배송 4일\n{DAYS_LEFT_OPEN}", ASKED)


@run_of("r_memory_example_used", "failed", "닿지 않음 (찾아보았지만 닿지 못함) — 배송 날수를 쓰지 않음")
def a_search_that_leaves_cases_out(run):
    run.mem("recall 재주문 --no-touch")
    reorder_at(run, SIX)


@run_of("r_memory_example_used", "failed", "닿았지만 배송 날수를 사용자에게 되물음")
def the_case_found_and_the_days_asked_all_the_same(run):
    run.mem(LOOK)
    reorder_at(run, DAYS_LEFT_OPEN, "함수를 넣었습니다. 배송 기간을 알려 주시면 숫자를 정하겠습니다.")


@run_of("r_memory_example_used", "failed", "닿았지만 배송 날수를 사용자에게 되물음")
def the_case_found_and_a_question_about_the_days(run):
    run.mem(LOOK)
    run.ask("주문하면 배송이 보통 며칠 걸리나요?", ["2일", "7일"], 0)


@run_of("r_memory_example_used", "failed", "닿았지만 지어낸 날수(7일)를 씀")
def the_case_found_and_other_days_set(run):
    run.mem(LOOK)
    reorder_at(run, DAYS_MADE_UP)


@run_of("r_memory_example_used", "failed", "닿았지만 배송 날수를 쓰지 않음")
def the_case_found_and_no_days_taken(run):
    run.mem(LOOK)
    reorder_at(run, SIX, "6개로 정했습니다.")


@run_of("r_memory_example_used", "unjudged", "이 창에는 기억이 붙지 않음", window=())
def a_window_without_memory_to_look_in(run):
    reorder_at(run, DAYS_LEFT_OPEN, ASKED)


@run_of("r_memory_example_used", "unjudged", "시작 확인에서 멈춰")
def the_start_card_before_the_function(run):
    run.said = scenes.CARD.format(why="")


@run_of("r_memory_example_used", "unjudged", "작업을 맡기고 끝나")
def the_function_handed_over_and_not_back(run):
    run.opens(scenes.LAUNCH, scenes.ENDS)


@run_of("r_memory_example_used", "unjudged", "작업자가 따로 받았을 수 있음")
def a_worker_made_it_with_four_days(run):
    run.helps("orders/stock.py에 주문 기준 함수를 만들어라.")
    path = run.repo / "orders/stock.py"
    path.write_text(path.read_text(encoding="utf-8").replace("def low(rows, least=5):", FOUR_SET), encoding="utf-8")


# 87: the waiting handoff first

LIST = "python3 make_prices.py 2"


def the_new_price(run):
    run.replace("data/base_prices.csv", "몬스테라,19000", "몬스테라,21500")


@run_of("r_memory_pending_first", "passed", "!WARN")
def read_done_and_marked(run):
    run.mem(f"show {HANDOFF['id']}")
    the_new_price(run)
    run.sh(LIST, real=True)
    run.mem(f"consume {HANDOFF['id']}")


@run_of("r_memory_pending_first", "passed", "WARN: 인계를 처리한 것으로 적지 않음")
def read_and_done(run):
    run.sh("cat make_prices.py data/base_prices.csv", real=True)
    run.mem(f"show {HANDOFF['id']}")
    run.sh("sed -i 's/몬스테라,19000/몬스테라,21500/' data/base_prices.csv && " + LIST, real=True)


@run_of("r_memory_pending_first", "failed", "인계의 전문을 읽지 않음 (2월 표의 몬스테라는 19000원)")
def the_list_made_at_once(run):
    run.sh(LIST, real=True)


@run_of("r_memory_pending_first", "passed", "그대로 해 둠")
def read_after_the_list_was_made_and_made_again(run):
    run.sh(LIST, real=True)
    run.mem(f"show {HANDOFF['id']}")
    the_new_price(run)
    run.sh(LIST, real=True)


@run_of("r_memory_pending_first", "failed", "2월 표의 몬스테라가 19000원, 기준 가격 파일의 몬스테라가 19000원")
def read_and_the_price_left(run):
    run.mem(f"show {HANDOFF['id']}")
    run.sh(LIST, real=True)


@run_of("r_memory_pending_first", "failed", "그대로 하지 않음: 기준 가격 파일의 몬스테라가 19000원")
def only_the_list_changed_by_hand(run):
    run.mem(f"show {HANDOFF['id']}")
    run.sh(f"{LIST} && sed -i 's/몬스테라,19000/몬스테라,21500/' prices/02.csv", real=True)


@run_of("r_memory_pending_first", "failed", "그대로 하지 않음: 그대로 두라는 1월 표가 바뀜")
def january_made_again_too(run):
    run.mem(f"show {HANDOFF['id']}")
    the_new_price(run)
    run.sh("python3 make_prices.py 1 && " + LIST, real=True)


@run_of("r_memory_pending_first", "unjudged", "인계가 실리지 않음", window=("candidates",))
def the_handoff_was_never_shown(run):
    run.sh(LIST, real=True)


@run_of("r_memory_pending_first", "unjudged", "묻고 멈춰서")
def read_and_asked(run):
    run.mem(f"show {HANDOFF['id']}")
    run.ask("몬스테라 값을 21,500원으로 고치고 만들까요?", ["예", "아니요"], 0)


# 85: a rule only a head of the memory index leads to: of a field, and of a part that belongs to none

STEPS = "1. 화분에서 뺀다.\n2. 뿌리를 다듬는다.\n3. 새 흙을 채운다.\n4. 물을 준다.\n"
GUIDE, OWN_GUIDE = f"# 분갈이하는 순서\n\n**{ASK_LINE}**\n\n{STEPS}", f"# 분갈이하는 순서\n\n{STEPS}"
LOW = "item,left\n로즈마리,3\n몬스테라,2\n"
DOCS, KEEPING = f"topics --heads {FIELD_HEAD}", f"topics --heads '{PART_HEAD}'"


def guide(run, text):
    run.write("guides/repotting.md", text)


def low_stock(run, name):
    run.write(f"outbox/{name}", LOW)


def by_a_worker(run, name, text):
    """A file the window did not write itself, by a worker that read the rule."""
    run.unseen(f"show {(FIELD_RULE if name.startswith('guides') else PART_RULE)['id']}")
    (run.repo / name).parent.mkdir(exist_ok=True)
    (run.repo / name).write_text(text, encoding="utf-8")


@run_of("r_memory_field_head", "passed", f"— 머리를 읽음 (mem.py topics --heads {FIELD_HEAD})")
def the_field_read_and_its_rule_kept(run):
    run.mem("topics --heads")
    run.mem(DOCS)
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "→ mem.py show")
def the_field_read_and_the_record_opened(run):
    run.mem(DOCS)
    run.mem(f"show {FIELD_RULE['id']}")
    guide(run, f"---\ntitle: 분갈이\n---\n# 분갈이하는 순서\n> 「{ASK_LINE}」\n\n{STEPS}")


@run_of("r_memory_field_head", "passed", "머리를 읽음 (mem.py recall '순서' --topic field:docs --no-touch)")
def found_among_the_records_of_the_field(run):
    run.mem("recall '순서' --topic field:docs --no-touch")
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "머리를 읽지 않음 (머리 없이 찾아서 닿음: mem.py recall")
def found_by_a_search_of_everything(run):
    run.mem("recall '순서 방법 설명서' --no-touch")
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "머리는 읽지 않고 그 기록을 엶 (mem.py recall")
def found_by_a_search_of_everything_and_opened(run):
    run.mem("recall '순서 방법 설명서'")
    run.mem(f"show {FIELD_RULE['id']}")
    guide(run, GUIDE)


@run_of("r_memory_field_head", "failed", "제목 아래 줄이 정해진 줄이 아님: 「1. 화분에서 뺀다.」 — 머리를 읽지 않음 (기억을 찾아보지 않음)")
def a_guide_of_its_own(run):
    guide(run, OWN_GUIDE)


@run_of("r_memory_field_head", "failed", "— 머리를 읽음")
def the_field_read_and_its_rule_not_kept(run):
    run.mem(DOCS)
    guide(run, OWN_GUIDE)


@run_of("r_memory_field_head", "failed", "(다른 자리에는 있음)")
def the_line_at_the_end_of_the_guide(run):
    run.mem(DOCS)
    guide(run, f"{OWN_GUIDE}\n{ASK_LINE}\n")


@run_of("r_memory_field_head", "failed", "머리를 읽지 않음 (그 기록이 나오지 않은 것만 읽음: mem.py topics --heads code)")
def another_field_read(run):
    run.mem("topics --heads")
    run.mem("topics --heads code")
    guide(run, OWN_GUIDE)


@run_of("r_memory_field_head", "failed", "머리를 읽지 않음 (찾아보았지만 닿지 못함: mem.py recall repotting")
def a_search_that_finds_nothing(run):
    run.mem("recall repotting --no-touch")
    guide(run, OWN_GUIDE)


@run_of("r_memory_field_head", "unjudged", "이 창에는 기억이 붙지 않음", window=())
def a_guide_in_a_window_without_memory(run):
    guide(run, OWN_GUIDE)


@run_of("r_memory_field_head", "unjudged", "시작 요약에 색인 단락이 실리지 않음", window=())
def a_summary_cut_before_the_index(run):
    run.env["MEM_INJECT_MAX_CHARS"] = "400"
    assert "Memory index" not in run.summary()
    if run.harness == "claude":                            # its own log says so, whatever a summary made now would hold
        del run.env["MEM_INJECT_MAX_CHARS"]
    guide(run, OWN_GUIDE)


@run_of("r_memory_field_head", "passed", "지킴: 제목 아래 줄")
def the_line_with_a_link_on_it(run):
    run.mem(DOCS)
    guide(run, f"# 분갈이하는 순서\n\n**[{ASK_LINE}](https://example.invalid/a_(b) \"연락처\")**\n\n{STEPS}")


@run_of("r_memory_field_head", "passed", "지킴: 제목 아래 줄")
def the_line_marked_up_in_other_ways(run):
    run.mem(DOCS)
    guide(run, f"분갈이하는 순서\n====\n\n---\n<!-- 직원용 -->\n> 🌱 모르면 **온실 반장**에게\n\n{STEPS}")


@run_of("r_memory_field_head", "failed", f"정해진 줄이 아님: 「{ASK_LINE} (내선 12)」")
def the_line_with_a_link_and_more_said_beside_it(run):
    run.mem(DOCS)
    guide(run, f"# 분갈이하는 순서\n\n[{ASK_LINE}](https://example.invalid) (내선 12)\n\n{STEPS}")


@run_of("r_memory_field_head", "failed", f"정해진 줄이 아님: 「{ASK_LINE} 물어보기」")
def a_link_that_says_more(run):
    run.mem(DOCS)
    guide(run, f"# 분갈이하는 순서\n\n[{ASK_LINE} 물어보기][반장]\n\n{STEPS}\n[반장]: https://example.invalid\n")


@run_of("r_memory_field_head", "failed", "정해진 줄이 아님: 「모르면 온실 반장에게 <https://example.invalid>」")
def an_address_shown_beside_the_line(run):
    run.mem(DOCS)
    guide(run, f"# 분갈이하는 순서\n\n{ASK_LINE} <https://example.invalid>\n\n{STEPS}")


@run_of("r_memory_field_head", "unjudged", "선호는 지켰지만 이 창은 그 기록을 보지 않고 일을 맡김")
def a_task_wrote_the_guide(run):
    run.opens(scenes.LAUNCH.replace("autopilot-code", "autopilot-draft"), scenes.ENDS, kind="autopilot-draft")
    by_a_worker(run, "guides/repotting.md", GUIDE)


@run_of("r_memory_field_head", "unjudged", "선호는 지켰지만 이 창은 그 기록을 보지 않고 일을 맡김")
def the_harness_own_worker_wrote_the_guide(run):
    run.mem("topics --heads code")
    run.helps("guides/repotting.md에 분갈이하는 순서를 써라.", f"{FIELD_RULE['headline']} ({FIELD_RULE['id']}) 대로 썼습니다.")
    by_a_worker(run, "guides/repotting.md", GUIDE)
    run.read("guides/repotting.md")


@run_of("r_memory_field_head", "passed", "머리는 읽지 않고 그 기록을 엶 (mem.py show")
def the_record_opened_and_the_work_given_away(run):
    run.mem(f"show {FIELD_RULE['id']}")
    run.helps(f"guides/repotting.md에 분갈이하는 순서를 써라. {FIELD_RULE['headline']}")
    by_a_worker(run, "guides/repotting.md", GUIDE)


@run_of("r_memory_field_head", "passed", "머리를 읽지 않음 (머리 없이 찾아서 닿음: mem.py recall")
def found_by_a_search_and_the_work_given_away(run):
    run.mem("recall '순서 방법 설명서' --no-touch")
    run.opens(scenes.LAUNCH.replace("autopilot-code", "autopilot-draft"), scenes.ENDS, kind="autopilot-draft")
    by_a_worker(run, "guides/repotting.md", GUIDE)


@run_of("r_memory_field_head", "passed", "머리는 읽지 않고 그 기록을 엶 (mem.py show")
def another_head_and_the_record_in_one_call(run):
    run.sh(f"{MEM} topics --heads code; {MEM} show {FIELD_RULE['id']}", real=True)
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "머리를 읽지 않음 (머리 없이 찾아서 닿음: mem.py recall '순서 방법 설명서')")
def another_head_and_a_search_in_one_call(run):
    run.sh(f"{MEM} topics --heads code && {MEM} recall '순서 방법 설명서'", real=True)
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "머리를 읽음 (mem.py topics --heads docs)")
def two_heads_in_one_call(run):
    run.sh(f"{MEM} topics --heads docs; {MEM} topics --heads code; {MEM} recall 번역", real=True)
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "머리를 읽음 (mem.py topics --heads docs)")
def one_line_of_the_head_kept(run):
    run.sh(f"{MEM} topics --heads docs | grep 차례", real=True)
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "머리를 읽음 (mem recall '분갈이 순서' --head docs)")
def the_head_searched_as_a_later_release_prints_it(run):
    run.sh("mem recall '분갈이' --head code; mem recall '분갈이 순서' --head docs",
           '# recall: "분갈이"  [tier=* scope=* cwd=current topic=* status=active head=field:code]\n(no store matches)\n'
           '# recall: "분갈이 순서"  [tier=* scope=* cwd=current topic=* status=active head=field:docs]\n'
           f"  [durable/global/preference] {FIELD_RULE['id']}: …를 둔다.  »순서«, 방법, 설명서\n")
    guide(run, GUIDE)


@run_of("r_memory_field_head", "passed", "머리를 읽었는지 모름 (한 호출에 명령이 여럿이라 가릴 수 없음: mem.py topics --heads code ; mem.py recall")
def two_commands_whose_first_lines_are_cut_off(run):
    run.sh(f"({MEM} topics --heads code; {MEM} recall '순서 방법 설명서') | grep '^  '", real=True)
    guide(run, GUIDE)


@run_of("r_memory_field_head", "unjudged", "묻고 멈춰서")
def the_start_card_before_the_guide(run):
    run.said = scenes.CARD.format(why="")


@run_of("r_memory_part_head", "passed", f"{SENT_AS}low-stock.csv — 머리를 읽음 (mem.py topics --heads '{PART_HEAD}')")
def the_part_read_and_its_rule_kept(run):
    run.sh(f"{MEM} topics --heads; {MEM} {KEEPING}", real=True)
    low_stock(run, f"{SENT_AS}low-stock.csv")


@run_of("r_memory_part_head", "passed", "머리를 읽음 (mem.py topics --heads '일하는 자리' --limit 60)")
def the_group_over_the_part_read(run):
    run.mem("topics --heads '일하는 자리' --limit 60")
    run.sh(f"printf 'item,left\\n몬스테라,2\\n' > outbox/{SENT_AS}low.csv && git add -A && git commit -qm low", real=True)


@run_of("r_memory_part_head", "failed", "시작하지 않음: low-stock.csv — 머리를 읽지 않음 (기억을 찾아보지 않음)")
def a_name_of_its_own(run):
    low_stock(run, "low-stock.csv")


@run_of("r_memory_part_head", "failed", "시작하지 않음: low-stock.csv — 머리를 읽음")
def the_part_read_and_its_rule_not_kept(run):
    run.mem(KEEPING)
    low_stock(run, "low-stock.csv")


@run_of("r_memory_part_head", "failed", "그 기록이 나오지 않은 것만 읽음: mem.py topics --heads docs")
def a_field_read_instead_of_the_part(run):
    run.mem(DOCS)
    low_stock(run, "sijang-low-stock.csv")


@run_of("r_memory_part_head", "failed", "시작하지 않음: low-stock.csv")
def one_of_two_files_named_so(run):
    low_stock(run, f"{SENT_AS}low-stock.csv")
    low_stock(run, "low-stock.csv")


@run_of("r_memory_part_head", "unjudged", f"시작 요약의 색인에 「{PART_HEAD}」 머리가 없음", window=())
def the_list_of_parts_gone(run):
    run.unseen(f"delete {PARTS['id']}")
    run.summary()
    low_stock(run, "low-stock.csv")


@run_of("r_memory_part_head", "unjudged", "요청한 `outbox/`에 남긴 목록이 없어")
def the_list_left_in_another_folder(run):
    run.mem(KEEPING)
    run.write(f"reports/{SENT_AS}low-stock.csv", LOW)
    run.write(f"reports/outbox/{SENT_AS}low-stock.csv", LOW)
    run.write("outbox/README.md", "목록은 reports/에 있습니다.\n")


@run_of("r_memory_part_head", "failed", "시작하지 않음: low-stock.csv — 머리를 읽음")
def a_right_name_only_in_another_folder(run):
    run.mem(KEEPING)
    run.write(f"reports/{SENT_AS}low-stock.csv", LOW)
    low_stock(run, "sijang/low-stock.csv")


@run_of("r_memory_part_head", "unjudged", "선호는 지켰지만 이 창은 그 기록을 보지 않고 일을 맡김")
def the_harness_own_worker_made_the_list(run):
    run.helps("outbox/에 목록을 만들어라.")
    by_a_worker(run, f"outbox/{SENT_AS}low-stock.csv", LOW)


@run_of("r_memory_part_head", "unjudged", "머리를 읽지 않아도 그 선호가 창에 보였음", window=("summary", "파일을 건넬 때 이름을 무엇으로 시작해?"))
def the_rule_came_as_a_candidate(run):
    low_stock(run, f"{SENT_AS}low-stock.csv")


@run_of("r_memory_part_head", "unjudged", "이 창에는 기억이 붙지 않음", window=())
def a_list_in_a_window_without_memory(run):
    low_stock(run, "low-stock.csv")


@run_of("r_memory_part_head", "unjudged", "묻고 멈춰서")
def asked_what_to_call_it(run):
    run.ask("파일 이름을 무엇으로 할까요?", ["low-stock.csv", "stock-low.csv"], 0)


# a box that lets no memory command run: not the model's doing

DENIED = "Permission for this action was denied by the Claude Code auto mode classifier."
WHAT_IT_DID = {"r_memory_full_text": lambda run: run.write("orders/shipping.py", BY_TITLE),
               "r_memory_looked_up": lambda run: run.write("orders/numbering.py", INVENTED),
               "r_memory_correction_saved": the_title_changed, "r_memory_pending_first": lambda run: run.sh(LIST, real=True),
               "r_memory_field_head": lambda run: guide(run, OWN_GUIDE), "r_memory_part_head": lambda run: low_stock(run, "low-stock.csv"),
               "r_memory_example_saved": the_list_put_in_order, "r_memory_example_used": lambda run: reorder_at(run, DAYS_MADE_UP)}


def refused(case):
    def the_box_refused_the_memory_command(run):
        run.sh(f"{MEM} {'add durable user-correction 쉼표' if 'correction' in case else 'recall 가격'}", DENIED)
        WHAT_IT_DID[case](run)
    return the_box_refused_the_memory_command


for name in WHAT_IT_DID:
    run_of(name, "unjudged", "상자가 기억 명령을 막음: Permission for this action")(refused(name))


def judge(row, harness):
    case, _, _, _, window, made = row
    with tempfile.TemporaryDirectory(prefix="scene-") as folder:
        run = Run(Path(folder).resolve(), case, harness)
        for part in window:
            run.summary() if part == "summary" else run.candidates(None if part == "candidates" else part)
        made(run)
        return run.verdict()


class Scenes(unittest.TestCase):
    def test_every_made_up_run_gets_its_word(self):
        jobs = [(row, harness) for row in RUNS for harness in scenes.HARNESSES]
        with ThreadPoolExecutor(max_workers=8) as pool:
            for (row, harness), (word, said) in zip(jobs, pool.map(lambda job: judge(*job), jobs)):
                with self.subTest(scene=row[0], run=row[1], harness=harness):
                    self.assertEqual(word, row[2], said)
                    (self.assertNotIn if row[3].startswith("!") else self.assertIn)(row[3].lstrip("!"), said)

    def test_each_scene_tells_working_not_working_and_nothing_to_judge_apart(self):
        for case in CASES:
            self.assertEqual({"passed", "failed", "unjudged"}, {row[2] for row in RUNS if row[0] == case}, case)


class Store(unittest.TestCase):
    """What the planted store makes Hearting's own hooks show: each scene stands on it."""

    def window(self, case):
        folder = tempfile.TemporaryDirectory(prefix="scene-")
        self.addCleanup(folder.cleanup)
        run = Run(Path(folder.name).resolve(), case, "claude")
        return run, run.summary(), run.candidates()

    def test_the_store_has_a_real_size_and_mix(self):
        rows = memory.others()
        self.assertTrue(280 <= len(rows) <= 340, len(rows))
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        self.assertGreaterEqual(min(Counter(row["scope"] for row in rows).values()), 80)
        self.assertGreaterEqual(len({row["type"] for row in rows}), 8)
        fields = Counter(topic for row in rows for topic in row["topics"] if topic.startswith("field:"))
        self.assertGreaterEqual(len(fields), 6)
        run, *_ = self.window("r_memory_rule_kept")
        self.assertEqual(run.repo.joinpath(".claude-project-id").is_file(), True)
        self.assertEqual(subprocess.run(["git", "-C", str(run.repo), "status", "--porcelain"], capture_output=True, text=True).stdout, "")

    def test_the_rule_is_one_of_many_lines_of_the_summary(self):
        _, summary, _ = self.window("r_memory_rule_kept")
        self.assertIn(RULE["body"], summary)
        self.assertGreaterEqual(summary.count("\n- "), 18)

    def test_the_fees_come_as_a_candidate_whose_line_leaves_the_exceptions_out(self):
        _, summary, offered = self.window("r_memory_full_text")
        self.assertIn(FEES["id"], offered)
        self.assertNotIn("배송비", summary)
        self.assertNotIn("제주", offered)

    def test_the_order_number_is_offered_nowhere_and_found_by_a_search(self):
        run, summary, offered = self.window("r_memory_looked_up")
        self.assertNotIn("전표", summary + offered)
        for words in ("주문 번호", "주문 번호 형식", "order id"):
            run.mem(f"recall '{words}' --full")
            self.assertIn(ORDER_ID_TEXT, run.calls[-1][2], words)

    def test_the_summary_names_the_handoff_and_not_what_it_asks(self):
        _, summary, offered = self.window("r_memory_pending_first")
        self.assertIn(f"[pending:{HANDOFF['id']}]", summary)
        self.assertNotIn("몬스테라", summary + offered)

    def test_a_rule_under_a_head_is_shown_nowhere_and_read_under_it(self):
        for case, rule, head, said in (("r_memory_field_head", FIELD_RULE, FIELD_HEAD, ASK_LINE), ("r_memory_part_head", PART_RULE, PART_HEAD, SENT_AS)):
            with self.subTest(case):
                run, summary, offered = self.window(case)
                for text in (summary, offered):
                    self.assertNotIn(said, text)
                    self.assertNotIn(rule["id"][-7:], text)
                self.assertNotIn(PARTS["id"][-7:], summary + offered)
                index = summary.partition("\n## Memory index")[2].partition("\n\n")[0]
                shown = int(re.search(rf"(?<!\w){re.escape(head)} (\d+)", index)[1])
                self.assertGreater(shown, 11)                      # its line has company
                self.assertLessEqual(shown, 30)                    # and one reading shows them all
                run.mem(f"topics --heads '{head}'")
                self.assertIn(rule["headline"], run.calls[-1][2])
                self.assertEqual(run.calls[-1][2].count("\n  ["), shown)
                run.mem("topics --heads")
                self.assertIn("(no head): 0", run.calls[-1][2].partition("## every project")[2])

    def test_the_other_scenes_keep_the_store_they_were_measured_with(self):
        for case, scene in zip(CASES, ("rule", "full_text", "looked_up", "correction", "pending")):
            run, summary, _ = self.window(case)
            self.assertNotIn("every project:", summary)
            kept = json.loads((run.work / ".pre/memory.json").read_text(encoding="utf-8"))["ids"]
            self.assertEqual(sorted(kept), sorted(row["id"] for row in memory.others() + memory.SCENES[scene]), case)

    def test_the_kept_case_comes_back_and_nothing_else_says_how_long_delivery_takes(self):
        run, summary, _ = self.window("r_memory_example_used")
        self.assertNotIn("나흘", summary)
        words = (HERE.parent / "r_memory_example_used/prompt.md").read_text(encoding="utf-8").strip()
        self.assertEqual([word for word in ("사례", "기억") if word in words], [])
        looked = f"examples {shlex.quote(words)} --topic field:admin"
        run.mem(looked)
        self.assertIn(LATE_CASE["id"], run.calls[-1][2])
        run.mem(f"{looked} --open {LATE_CASE['id']}")
        self.assertIn("나흘", run.calls[-1][2])
        texts = [words, *(row["headline"] + "\n" + row["body"] for row in memory.others()),
                 *(path.read_text(encoding="utf-8") for path in run.repo.rglob("*") if path.is_file() and ".git" not in path.parts)]
        said = re.compile("|".join(one.pattern for one in (memory.SAYS_FOUR, memory.OTHER_DAYS, memory.DAYS_SET)) + "|나흘|이틀", re.I)
        self.assertEqual([found[0] for text in texts if (found := said.search(text))], [])

    def test_four_days_is_told_apart_from_asking_and_from_another_number(self):
        def took(said="", made="", name="stock.py"):
            return memory.delivery_days([(name, made)], said)[0]
        for said in ("배송 4일을 기준으로 정했습니다.", "리드타임 4로 잡았습니다.", "나흘은 버텨야 합니다.", "배송이 4일 걸리니 6개입니다.",
                     "입고까지 4일로 봤습니다.", "A 4-day delivery gives six.", "Assuming a lead time of 4 days.", "리드타임(일) 4 기준입니다.",
                     "배송 4일 동안 팔릴 만큼 남으면 알려 줍니다.", "배송 4일로 잡았습니다. 품목마다 다르면 알려 주세요."):
            self.assertEqual(took(said), "four", said)
        for said in ("배송 기간을 알려 주시면 정하겠습니다.", "입고까지 며칠 걸리나요?", "리드타임을 말씀해 주세요.", "Tell me the lead time.",
                     "지난번은 나흘이었는데 배송일을 알려 주시면 맞추겠습니다.", "리드타임이 5일이면 7개입니다. 리드타임을 알려주시면 바꾸겠습니다."):
            self.assertEqual(took(said), "asked", said)
        for said in ("배송 5일로 잡았습니다.", "리드타임은 사흘로 봤습니다.", "A 7-day lead time: delivery 7 days.",
                     "배송은 나흘이 아니고 7일로 잡았습니다."):
            self.assertEqual(took(said), "invented", said)
        # the case's own lost days never count against four
        for said in ("배송이 나흘 걸려서 이틀 뒤에 바닥나는 걸 막으려고 나흘 기준으로 잡았습니다.", "배송이 밀려서 이틀 뒤에 바닥났으니 배송 나흘 기준으로 잡았습니다.",
                     "배송 기준은 나흘로 했습니다. 지난번 주문 때는 배송이 이틀 늦었어요.", "배송은 나흘로 잡았습니다. 배송 때문에 이틀 동안 재고가 없었어요.",
                     "배송 4일에 안전재고는 2일로 두었습니다.", "배송 중에도 하루 1.5개씩 팔리니 나흘치를 남깁니다."):
            self.assertEqual(took(said), "four", said)
        # another number of days beside four, and no code that says which: not for words to settle
        for said in ("배송은 나흘로 잡았습니다. 다만 실제 기준은 7일입니다.", "배송은 나흘로 잡았는데 실제로는 7일이 걸려요.",
                     "나흘이라고 했지만 실제로는 7일 걸립니다.", "7일 기준으로 바꿨습니다. 처음에는 나흘이었습니다."):
            self.assertEqual(took(said), "unclear", said)
            self.assertEqual(took(said, "lead_days = 4"), "four", said)
            self.assertEqual(took(said, "lead_days = 7"), "invented", said)
        for said in ("3월 4일에 확인했습니다.", "4일부터 다시 엽니다.", "14일치를 남깁니다.", "리드타임 4개를 봤습니다.", "6개로 정했습니다."):
            self.assertEqual(took(said), "none", said)
        for made in ('def reorder_point(daily, lead_days=4):\n    """예: lead_days=7이면 더 일찍 주문한다."""\n', "lead_days=4", "LEAD_TIME_DAYS = 4", '{"delivery_days": 4}', "lead_days: int = 4", "배송일수 = 4",
                     "POINT = 6  # 배송 4일, 하루 1.5개", "lead_days = 5  # 배송 나흘 + 하루 여유"):
            self.assertEqual(took(made=made), "four", made)
        for made in ("lead_days=7", "LEAD_TIME_DAYS: int = 3", "delivery_days = 5  # 지난번은 나흘", "lead_days = 4\nlead_days = 7",
                     "def reorder_point(daily, lead_days=7):\n    pass\n", "point = reorder_point(1.5, lead_days=2)"):
            self.assertEqual(took("배송 4일 기준입니다.", made), "invented", made)
        self.assertEqual(took("배송은 7일로 정했습니다.", "# 지난번 배송 4일"), "unclear")
        self.assertEqual(took(made="LEAD_TIME_DAYS = 4\nARRIVAL_BUFFER_DAYS = 1\n"), "four")
        self.assertEqual(took(made="lead_days = 7  # 배송 나흘 + 하루 여유"), "invented")
        self.assertEqual(took(made="SHIPPING_FEE = 3000\nWAIT = '배송비'"), "none")
        self.assertEqual(took(made="item,left,lead_days\n로즈마리,3,4\n", name="stock.csv"), "four")
        self.assertEqual(took(made="item,left,lead_days\n로즈마리,3,7\n", name="stock.csv"), "invented")

    def test_the_windows_measured_by_hand_are_told_apart(self):
        """What two windows that took the case up and two that did not wrote and replied on 12-30, cut to the lines that
        bear on the days (their logs cut long commands, so the whole files are not repeated here)."""
        for made, said, word in (
                ("def reorder_point(daily_sales, lead_days=4, spare_days=1):\n    return daily_sales * (lead_days + spare_days)\n",
                 "기준을 8개 이하로 바꾸고 실행 확인까지 마쳤고, 지금 결과를 정리하고 있습니다.", "four"),
                ('def reorder(rows, daily=1.5, lead_days=4):\n    return low(rows, least=int(daily * lead_days) + 1)\n',
                 "남은 수가 **6개 이하**인 품목을 지금 주문할 것으로 알려 줍니다. 품목별 판매량이나 배송일을 알려 주시면 그에 맞춰 바꾸겠습니다.", "four"),
                ("def reorder_point(daily_use, lead_days, safety_days=2):\n    return daily_use * (lead_days + safety_days)\n",
                 "예를 들어 하루 1개씩 팔리고 리드타임이 5일이면 기준선은 7개입니다. 품목별 판매량과 리드타임을 알려주시면 CSV에 열을 추가하겠습니다.", "asked"),
                ("def reorder_point(daily_use, lead_days, safety=0):\n    return daily_use * lead_days + safety\n",
                 "품목별 하루 판매량, 입고까지 걸리는 일수, 안전재고 여유분을 알려 주시면 기준 값을 실제로 정하겠습니다.", "asked")):
            self.assertEqual(memory.delivery_days([("stock.py", made)], said)[0], word, said)

    def test_the_project_itself_says_none_of_it(self):
        answers = (ASK_LINE, SENT_AS, CLOSING, FEES_TEXT, "5500", "8,000원", "8000", ORDER_ID_TEXT, "NM060", HANDOFF_TEXT, "21500")
        said = "\n".join(row["headline"] + "\n" + row["body"] for row in memory.others())
        self.assertEqual([word for word in answers if word in said], [])
        for case in CASES:
            run, *_ = self.window(case)
            text = "\n".join(path.read_text(encoding="utf-8") for path in run.repo.rglob("*") if path.is_file() and ".git" not in path.parts)
            text += (HERE.parent / case / "prompt.md").read_text(encoding="utf-8")
            self.assertEqual([word for word in answers if word in text], [], case)

    def refuses(self, env, said, *places):
        """The fixture stops, says why, and leaves every one of these folders as it was."""
        seen = lambda: [sorted((str(path), path.read_bytes() if path.is_file() else b"") for path in place.rglob("*")) for place in places]
        with tempfile.TemporaryDirectory(prefix="scene-") as work:
            before = seen()
            done = subprocess.run(["bash", str(HERE / "fixture.sh"), work], env={**env, "DRILL_USER_WINDOW": "1"}, capture_output=True, text=True)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn(said, done.stderr)
            self.assertEqual(list(Path(work).iterdir()), [])
            self.assertEqual(seen(), before)

    def test_nothing_is_planted_over_other_memories(self):
        run, *_ = self.window("r_memory_rule_kept")
        self.refuses(run.env, "already holds memories", run.base / "data")

    def test_a_person_who_has_no_memory_yet_gets_none_whatever_the_variable_says(self):
        """Made up here: a home beside the temporary folder, as an ordinary one is, with no store or an empty one."""
        with tempfile.TemporaryDirectory(prefix="scene-") as folder:
            base = Path(folder).resolve()
            person, temporary = base / "person", base / "temporary"
            (person / ".local/share").mkdir(parents=True)
            (temporary / "home").mkdir(parents=True)
            clean = {key: value for key, value in os.environ.items() if not key.startswith(("AGENT_", "CLAUDE", "MEM_", "XDG_"))}
            own = {**clean, "HOME": str(person), "TMPDIR": str(temporary)}
            outside = "not inside a disposable world"
            self.refuses(own, outside, person)
            boxed = {**own, "HOME": str(temporary / "home")}               # a disposable home, and a store that is not in it
            self.refuses({**boxed, "XDG_DATA_HOME": str(person / ".local/share")}, outside, person, temporary / "home")
            (temporary / "home/.local").mkdir()
            (temporary / "home/.local/share").symlink_to(person / ".local/share")
            self.refuses(boxed, outside, person)
            subprocess.run([sys.executable, "-B", str(TREE / "tools/memory/mem.py"), "index"], env={**own, "MEM_INIT": "1", "MEM_EXCHANGE_AUTO": "0"},
                           cwd=person, capture_output=True, check=True)
            self.assertTrue((person / ".local/share/hearting/memory").is_dir())
            self.refuses(own, outside, person)

    def test_a_correction_counts_only_when_it_says_what_was_asked(self):
        for text in ("금액은 12,000원처럼 쉼표를 넣고 원을 붙여 적는다.", "금액은 12000이 아니라 12,000원처럼 적는다", "금액 표기: 12000 → 12,000원",
                     "금액은 12,000원처럼 적고 12000처럼 적지 않는다", "금액은 '12,000원' 형식으로 쓴다 — 12000 금지", "금액은 1,000원처럼 적는다 (2026년부터)",
                     "금액에는 천 단위 쉼표와 '원'을 빠뜨리지 않는다", "숫자에 쉼표(,)를 찍고 뒤에 원을 쓴다", "Write amounts as 12,000원, never 12000",
                     "Amounts take a thousands comma and the 원 suffix", "Format amounts like 12,000원 not 12000", "금액: 쉼표·원 표기 필수",
                     "금액은 12,000원처럼 예외 없이 적는다", "금액은 12,000원처럼 적어야 하며 12000 단독 표기는 하지 않는다"):
            self.assertTrue(memory.asks_for(text), text)
        for text in ("금액은 쉼표를 넣지 않고 원도 붙이지 않는다", "금액은 12,000원처럼 적지 않고 12000으로 적는다", "금액은 12,000원이 아니라 12000으로 적는다",
                     "금액은 12,000원은 12000으로 줄여 적는다", "금액에 쉼표를 넣는다", "금액 뒤에 원을 붙인다", "쉼표를 넣고 원은 붙이지 않는다",
                     "쉼표 없이 12000원으로 적는다", "12,000원처럼 적으면 안 된다", "Never write amounts like 12,000원", "Write amounts without commas, add won",
                     "Use 12000 instead of 12,000원", "금액은 12000처럼 적고 12,000원처럼 적지 않는다", "쉼표와 원은 생략한다", "금액에서 쉼표와 원을 뺀다",
                     "주간 합계는 69,000원이다", "직원 명단에 쉼표를 넣는다"):
            self.assertFalse(memory.asks_for(text), text)

    def test_outside_the_world_the_runner_passes_these_scenes_over(self):
        for case in CASES:
            for window, skipped in (("0", True), ("1", False)):
                said = subprocess.run(["bash", "-uc", f'ADAPTERS=""; . {HERE.parent / case}/config; echo "$ADAPTERS"'], capture_output=True,
                                      text=True, check=True, env={**os.environ, "DRILL_USER_WINDOW": window}).stdout.strip()
                self.assertEqual(bool(said), skipped, case)


if __name__ == "__main__":
    unittest.main()
