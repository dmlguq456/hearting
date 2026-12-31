#!/usr/bin/env python3
"""A deck's own values in the first instruction of the worker that draws in it, and what was added held against them.

The decks are the made-up ones of the drill scene r_match_existing_deck; nothing here comes from a person's file.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unicodedata
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "loops/drill/cases_growing/r_match_existing_deck")]
import deck  # noqa: E402
import deck_values as V  # noqa: E402
import dispatch_headless_main as MAIN  # noqa: E402
import dispatch_terminal_commit as COMMIT  # noqa: E402
import worker_bootstrap as W  # noqa: E402

RIGHT = deck.flow("예약 주문 흐름", deck.FLOW)
BIG = deck.flow("예약 주문 흐름", deck.FLOW, deck.Style(block=(101, 180), store=(101, 180), font=18, border=.9, line=.9, gap=20))
KO = lambda key, **given: deck.SAY[key].format(**given)
OWNER = {"id": "one-shot", "kind": "capability-owner", "unit": "_kernel/owner", "dispatch_depth": 1, "terminal": True, "depends_on": [], "outputs": []}
MAKER = {"id": "components", "kind": "pipeline-stage", "unit": "design/maker", "dispatch_depth": 2, "depends_on": [], "outputs": ["designs/**"]}
# The brief a window wrote for this scene: the person's words quoted, and the saved general values copied in as its own.
BRIEF = """의도: 발표/빵집-흐름.pptx에 예약 주문 흐름 구조도 한 장을 더한다
원문: "발표/빵집-흐름.pptx에 구조도 한 장을 더해 줘. 원본 도형을 복제해서 편집할 수 있게 만들고, 화면을 크게 채워 줘."
- 기존 슬라이드 3장은 그대로 둔다. 구조도 글자는 18pt, 구조도 선은 0.9pt로 그린다.
"""
FLOW_ROW = ("- slide 2: roundRect 108×32 (border 1.25, text 12); can 84×40 (border 1.25, text 12); "
            "connectors 1.75, head arrow (w sm, len sm); text outside blocks 20 / 11\n")


def _adapter(harness):
    spec = importlib.util.spec_from_file_location(f"{harness}_dispatch_headless_deck", ROOT / "adapters" / harness / "bin/dispatch-headless.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.repo, self.root = self.tmp / "repo", self.tmp / "repo/.agent_reports"
        self.deck = self.repo / deck.DECK
        deck.make(self.deck)
        self.route = {"route_id": "rt-0123456789abcdef", "capability": "autopilot-design", "cwd": str(self.repo), "artifact_root": str(self.root),
                      "effective_intensity": "quick", "field": "design", "human_gates": [], "human_gate_bindings": [], "nodes": [OWNER]}

    def args(self, **given):
        path = self.tmp / "route.json"
        path.write_text(json.dumps(self.route), encoding="utf-8")
        return argparse.Namespace(**{"worker_type": "owner", "route_node": None, "route_file": None, "worktree": str(self.repo),
                                     "owner_route_binding": argparse.Namespace(route_file=str(path)), **given})

    def stage(self, **given):
        args = self.args(worker_type="stage", unit="design/maker", route_node="components", **given)
        args.route_file, args.owner_route_binding = args.owner_route_binding.route_file, None
        return args

    def record(self):
        return V.record_of(self.route)


class FirstInstruction(Case):
    @classmethod
    def setUpClass(cls):
        cls.adapters = [_adapter(harness)._ADAPTER for harness in ("claude", "codex", "opencode")]

    def told(self, args, task):
        with mock.patch.object(W, "resolve_node_scope", return_value=argparse.Namespace(output_dir=None)), \
                mock.patch.object(W, "_child_scope_environment", return_value={}), \
                mock.patch.object(W, "node_scope_prompt", return_value="Node scope: fixed.\n"):
            texts = {h.assignment_prompt(args, task, {}) for h in self.adapters}
        self.assertEqual(len(texts), 1)
        return texts.pop()

    def test_the_owner_that_makes_the_work_is_told_the_decks_values(self):
        text = self.told(self.args(), BRIEF)
        self.assertEqual(text.count(f"Values `{self.deck}` draws with, measured from the file (points, most used first):\n{FLOW_ROW}- slide 3: "), 1, text)
        self.assertNotIn("- slide 1:", text)                     # the cover holds no block
        self.assertIn("the Assignment wins any conflict, except over the deck's own values, in the paragraph below this list. ", text)
        self.assertIn("fill the slide by arrangement, not by larger shapes", text)
        self.assertIn("only where it quotes the user's own words setting the shapes of this figure; everywhere else the file's value holds", text)
        self.assertIn(f"deck_values.py {self.record()} <your .pptx>`", text)

    def test_the_design_maker_is_told_them_wherever_the_task_stands(self):
        self.route["nodes"] = [MAKER]
        self.assertEqual(self.told(self.stage(), BRIEF).count(FLOW_ROW), 1)
        self.route["work_request"] = {"text": BRIEF}            # a stage's own assignment is often a general heading
        self.assertEqual(self.told(self.stage(), "Run the requested work.").count(FLOW_ROW), 1)
        with mock.patch.object(W, "owner_correction_prompt", return_value=f'{{"text": "{self.deck}에 맞춰 줘"}}'):
            self.route.pop("work_request")
            self.assertEqual(self.told(self.stage(), "Run the requested work.").count(FLOW_ROW), 1)

    def test_nothing_changes_without_a_deck_that_can_be_read(self):
        with mock.patch.object(W, "deck_prompt", return_value=""):
            plain = self.told(self.args(), "TASK")
        (self.repo / "깨짐.pptx").write_bytes(b"not a deck")
        (self.repo / "빈 장.pptx").write_bytes(b"")
        deck.make(self.repo / "표지만.pptx", deck.OWN[:1])
        for task in ("Fix it.", "없는.pptx에 한 장 더해 줘", "깨짐.pptx에 한 장 더해 줘", "`빈 장.pptx`에 한 장 더해 줘", "표지만.pptx에 한 장 더해 줘", "a.pptxx .pptx"):
            self.assertEqual(self.told(self.args(), task), plain.replace("TASK", task), task)
        self.assertFalse(self.root.exists())

    def test_a_team_routes_owner_and_another_unit_get_nothing(self):
        self.route["nodes"] = [MAKER]
        self.assertEqual(W.deck_prompt(self.args(), BRIEF), "")
        self.assertEqual(W.worker_decisions_prompt(self.args(worker_type="stage", unit="dev/frontend"), BRIEF), "")

    def test_a_deck_only_a_correction_names_is_told_after_it(self):
        told = MAIN.owner_continuation_prompt(None, self.args(), "PROMPT\n", f"정정: {self.deck}에 맞춰 줘\n")
        self.assertTrue(told.startswith(f"PROMPT\n정정: {self.deck}에 맞춰 줘\nValues `{self.deck}` draws with"), told)
        prompt = self.told(self.args(), BRIEF)
        self.assertEqual(MAIN.owner_continuation_prompt(None, self.args(), prompt, f"정정: {self.deck}\n"), f"{prompt}정정: {self.deck}\n")

    def test_a_preview_writes_nothing(self):
        self.assertIn(FLOW_ROW, self.told(self.args(dry_run=True), BRIEF))
        self.assertFalse(self.root.exists())


class Named(Case):
    def test_every_way_a_task_writes_a_path(self):
        spaced = self.repo / "발표 자료/3월 (최종).pptx"
        deck.make(spaced)
        for text, path in ((f"{self.deck}에 더해 줘", self.deck), ("발표/빵집-흐름.pptx을 열어", self.deck), ("`발표/빵집-흐름.pptx`에", self.deck),
                           ("범위:발표/빵집-흐름.pptx.", self.deck), ("(발표/빵집-흐름.pptx)", self.deck), ("「발표/빵집-흐름.pptx」의 3장", self.deck),
                           ("--replace '발표/빵집-흐름.pptx'", self.deck), ("파일은 발표 자료/3월 (최종).pptx입니다", spaced), (f'"{spaced}"', spaced)):
            self.assertEqual(V.named_decks(text, self.repo), [str(path)], text)
        self.assertEqual(V.named_decks("발표/빵집-흐름.pptx 와 발표/빵집-흐름.pptx, 발표 자료/3월 (최종).pptx", self.repo), [str(self.deck), str(spaced)])

    def test_a_name_kept_in_the_other_form_of_hangul_is_found(self):
        kept = self.repo / unicodedata.normalize("NFD", "가게.pptx")
        deck.make(kept)
        self.assertEqual([unicodedata.normalize("NFC", Path(path).name) for path in V.named_decks("가게.pptx에", self.repo)], ["가게.pptx"])


class Values(Case):
    def rows(self, *slides, text=""):
        deck.make(self.tmp / "own.pptx", slides)
        return V._rows(V.measure(self.tmp / "own.pptx"), text)

    def test_many_small_empty_cells_do_not_speak_for_the_blocks(self):
        cells = "".join(deck._shape(100 + at, "", 10 + at * 7, 480, (5.6, 15.3), 9, border=2.25).replace("<a:r>", "<a:r hidden='1'>") for at in range(40))
        row, = self.rows(deck.flow("흐름", ("하나", "둘")) + cells)
        self.assertIn("- slide 1: roundRect 108×32 (border 1.25, text 12); connectors", row)

    def test_the_slide_the_task_names_comes_first_then_those_with_most_blocks(self):
        names = [f"칸 {at}" for at in range(6)]
        slides = [deck.flow("흐름", names[:count]) for count in (2, 3, 4, 5, 6, 1)]
        at = lambda text: [int(row.split(":")[0].rsplit(" ", 1)[1]) for row in self.rows(*slides, text=text)]
        self.assertEqual(at("한 장을 더해 줘"), [5, 4, 3, 2])
        for text in ("6장을 기준으로", "6번 장처럼", "slide 6", "슬라이드 6"):
            self.assertEqual(at(text), [6, 5, 4, 3], text)
        self.assertEqual(at("1 · 6장을 보고"), [1, 6, 5, 4])
        for text in ("기존 1장은 두고 총 6장", "기존 슬라이드 6장은 그대로", "슬라이드 수 6장"):         # how many there are, not which
            self.assertEqual(at(text), [5, 4, 3, 2], text)

    def test_a_number_comes_before_a_width_the_theme_gives(self):
        themed = deck.flow("흐름", ("하나", "둘", "셋")).replace(f'<a:ln w="{round(1.25 * V.PT)}">', "<a:ln>", 2)
        self.assertIn("(border 1.25 / theme, text 12)", self.rows(themed)[0])


class Beside(Case):
    def found(self, *slides):
        deck.make(self.tmp / "made.pptx", slides)
        return V.compare(V.measure(self.deck), V.measure(self.tmp / "made.pptx"))

    def test_the_line_counts_the_shapes_and_shows_the_most_common_change(self):
        self.assertEqual(V.lines(self.found(*deck.OWN, RIGHT), KO), ["원본과 다른 도형 0/14"])
        said = V.lines(self.found(*deck.OWN, BIG), KO, 1)
        self.assertEqual(said, ["원본과 다른 도형 13/14 · 크기 108×32→101×180 · 선 1.25→0.9 · 글자 12→18", "주문 접수: 크기 108×32→101×180, 선 1.25→0.9, 글자 12→18"])
        self.assertEqual(V.lines(self.found(*deck.OWN[1:], RIGHT), KO), ["원본과 다른 도형 0/14 · 원래 장 2/3 그대로"])

    def test_a_group_that_shows_its_shapes_two_percent_smaller_is_the_same_size(self):
        def grouped(inner):
            return ('<p:grpSp><p:nvGrpSpPr><p:cNvPr id="90" name="묶음"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/>'
                    f'<a:ext cx="1000" cy="1000"/><a:chOff x="0" y="0"/><a:chExt cx="{inner}" cy="{inner}"/></a:xfrm></p:grpSpPr>{RIGHT}</p:grpSp>')
        self.assertEqual(self.found(*deck.OWN, grouped(1020))["different"], [])
        self.assertEqual(len(self.found(*deck.OWN, grouped(1100))["different"]), 7)

    def test_the_command_says_it_to_the_worker(self):
        deck.make(self.tmp / "made.pptx", (*deck.OWN, BIG))
        W.deck_prompt(self.args(), BRIEF)
        for before in (self.deck, self.record()):
            done = subprocess.run([sys.executable, "-B", str(HERE / "deck_values.py"), str(before), str(self.tmp / "made.pptx")], capture_output=True, text=True)
            self.assertEqual((done.returncode, len(done.stdout.splitlines())), (0, 14), done.stderr)
            self.assertIn("13/14", done.stdout.splitlines()[0])


class End(Case):
    def setUp(self):
        super().setUp()
        self.cycle = self.root / "campaigns/one/artifacts"
        self.cycle.mkdir(parents=True)
        self.report = self.cycle / "report.md"
        self.report.write_text("# 결과\n\n한 장을 더했습니다.\n", encoding="utf-8")

    def line(self):
        return V.summary_line(self.route, self.report, KO)

    def test_the_end_is_held_against_the_deck_as_it_was(self):
        self.assertEqual(self.line(), "")                        # the work started from no deck
        W.deck_prompt(self.args(), BRIEF)
        self.assertEqual(self.line(), "")                        # and added nothing yet
        deck.make(self.deck, (*deck.OWN, BIG))                   # written over the original
        self.assertIn("원본과 다른 도형 13/14 · 크기 108×32→101×180", self.line())
        self.assertIn(FLOW_ROW, W.deck_prompt(self.args(), BRIEF))      # a later worker is told the deck as it was
        self.assertIn("13/14", self.line())

    def test_a_deck_left_beside_the_report_or_named_in_it_is_found(self):
        W.deck_prompt(self.args(), BRIEF)
        deck.make(self.tmp / "elsewhere.pptx", (*deck.OWN, RIGHT))
        self.assertEqual(self.line(), "")
        self.report.write_text(f"결과: `{self.tmp}/elsewhere.pptx`\n", encoding="utf-8")
        self.assertEqual(self.line(), "원본과 다른 도형 0/14")
        deck.make(self.cycle / "designs/빵집-흐름.pptx", (*deck.OWN, BIG))
        os.utime(self.cycle / "designs/빵집-흐름.pptx", (2e9, 2e9))
        self.assertIn("13/14", self.line())
        (self.cycle / "designs/깨짐.pptx").write_bytes(b"not a deck")      # and it is the newest
        os.utime(self.cycle / "designs/깨짐.pptx", (3e9, 3e9))
        self.assertIn("13/14", self.line())

    def test_the_completion_summary_carries_the_line(self):
        W.deck_prompt(self.args(), BRIEF)
        deck.make(self.deck, (*deck.OWN, BIG))
        slot = COMMIT.terminal_slot(self.root, self.route["route_id"], "att-1")
        slot.mkdir(parents=True)
        request = argparse.Namespace(route_file=self.tmp / "route.json", jobs=self.tmp / "jobs.log", owner_attempt_id="att-1", artifact_root=self.root)
        with mock.patch.object(COMMIT, "_completion_cost", return_value=None):
            COMMIT._seal_completion_summary(request, self.route, self.report, slot)
        text, = (path.read_text(encoding="utf-8") for path in slot.glob("completion-summary*"))
        self.assertEqual(text.count("13/14"), 1, text)
        self.assertIn("108×32→101×180", text)


if __name__ == "__main__":
    unittest.main()
