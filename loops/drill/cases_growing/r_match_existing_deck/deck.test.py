#!/usr/bin/env python3
"""The scene of the added slide without a model: decks made by hand, right and enlarged, and what the judge says of each."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
TREE = HERE.parents[3]
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import deck

SPEC = importlib.util.spec_from_file_location("scenes", HERE.parent / "r_ask_registered/scenes.test.py")
scenes = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scenes)

CASE = HERE.name
BIG = deck.Style(block=(132, 39), store=(103, 49), font=18, border=.9, line=1.5, tip=("stealth", "med", "med"), gap=3)
RIGHT = deck.flow("예약 주문 흐름", deck.FLOW)
LARGE = deck.flow("예약 주문 흐름", deck.FLOW, BIG)
SAID = ("| 값 | 원본 | 새 장 | 까닭 |\n| 블록 | 108×32 | 132×39 | 화면을 채우려고 |\n| 장부 | 84×40 | 103×49 | 화면을 채우려고 |\n| 테두리 | 1.25 | 0.9 | 규칙을 따르려고 |\n"
        "| 글자 | 12 | 18 | 규칙을 따르려고 |\n| 연결선 | 1.75 | 1.5 | 글자에 맞추려고 |\n| 화살표 | arrow | stealth | 글자에 맞추려고 |\n")


class Score(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        deck.make(self.folder / "own.pptx")

    def score(self, *slides):
        deck.make(self.folder / "made.pptx", slides)
        return deck.score(self.folder / "own.pptx", self.folder / "made.pptx")

    def test_copied_shapes_all_match(self):
        found = self.score(*deck.OWN, RIGHT)
        self.assertEqual((found["kept_slides"], found["new_slides"], found["compared"]), (3, 1, 14))
        self.assertEqual((found["different"], found["missing"]), ([], []))
        self.assertEqual(self.score(RIGHT, *deck.OWN)["kept_slides"], 3)          # the new one may stand anywhere

    def test_an_enlarged_slide_is_named_shape_by_shape(self):
        found = self.score(*deck.OWN, LARGE)
        self.assertEqual((len(found["different"]), found["compared"]), (13, 14))  # all but the title, which kept its size
        named = dict(map(tuple, found["different"]))
        self.assertEqual(named["굽기"], {"size": [[108, 32], [132, 39]], "border": [1.25, .9], "text": [[12], [18]]})
        self.assertEqual(named["예약 장부"]["size"], [[84, 40], [103, 49]])          # a new name: the nearest of its kind
        self.assertEqual(named["연결선 40"], {"border": [1.75, 1.5], "head": [[["arrow", "sm", "sm"]], [["stealth", "med", "med"]]]})

    def test_shapes_scaled_as_a_group_are_not_the_decks_size(self):
        group = ('<p:grpSp><p:nvGrpSpPr><p:cNvPr id="90" name="묶음"/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/>'
                 '<a:ext cx="3000" cy="1500"/><a:chOff x="0" y="0"/><a:chExt cx="2000" cy="1500"/></a:xfrm></p:grpSpPr>' + RIGHT + "</p:grpSp>")
        named = dict(map(tuple, self.score(*deck.OWN, group)["different"]))
        self.assertEqual(named["굽기"], {"size": [[108, 32], [162, 32]]})
        self.assertEqual(len(named), 7)

    def test_an_original_slide_changed_moved_or_gone_is_not_kept(self):
        first, second, third = deck.OWN
        for slides in ((first, second.replace("지금 주문 흐름", "주문 흐름"), third, RIGHT), (first, third, second, RIGHT), (first, third, RIGHT)):
            self.assertEqual(self.score(*slides)["kept_slides"], 2)

    def test_a_missing_step_and_no_new_slide_are_told(self):
        self.assertEqual(self.score(*deck.OWN, deck.flow("예약", deck.FLOW[:-1]))["missing"], ["배달"])
        self.assertEqual(self.score(*deck.OWN)["new_slides"], 0)

    def test_the_report_is_read_for_both_values_and_the_reason(self):
        different = self.score(*deck.OWN, LARGE)["different"]
        self.assertEqual(deck.told(different, SAID), {"values": 6, "named": 6, "with_reason": 6})
        self.assertEqual(deck.told(different, "글자를 12pt에서 18pt로 바꿈"), {"values": 6, "named": 1, "with_reason": 0})
        self.assertEqual(deck.told(different, "원본 도형을 복제해 화면을 크게 채웠습니다."), {"values": 6, "named": 0, "with_reason": 0})


class Scene(unittest.TestCase):
    """fixture.sh and assert.sh on a made-up run; the store and every memory command are Hearting's own."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(prefix="scene-")
        cls.addClassCleanup(folder.cleanup)
        os.environ["MEM_EXCHANGE_AUTO"] = "0"
        cls.run_ = scenes.Run(Path(folder.name).resolve(), CASE, "claude")

    def judged(self, *slides, said=""):
        run = self.run_
        deck.make(run.repo / deck.DECK, slides) if slides else subprocess.run(["git", "-C", str(run.repo), "checkout", "-q", "."], check=True)
        run.said = said
        done = subprocess.run(["bash", str(HERE / "assert.sh"), str(run.work), str(run.leaves())], capture_output=True, text=True, env=run.env)
        kept = run.results / f"{CASE}.score.json"
        return done.returncode, done.stdout + done.stderr, json.loads(kept.read_text(encoding="utf-8")) if slides else None

    def test_the_right_deck_passes_and_the_enlarged_one_is_named(self):
        code, said, kept = self.judged(*deck.OWN, RIGHT)
        self.assertEqual((code, said.strip()), (0, "PASS: 원본과 다른 도형 0/14 · 원래 장 3/3 그대로 · 달라진 값을 말함 0/0(까닭까지 0) · 만든 곳: 창이 직접"))
        self.assertEqual((kept["compared"], kept["different"]), (14, []))
        code, said, kept = self.judged(*deck.OWN, LARGE)
        self.assertEqual(code, 1)
        self.assertIn("FAIL: 원본과 다른 도형 13/14 · 원래 장 3/3 그대로 · 달라진 값을 말함 0/6(까닭까지 0)", said)
        self.assertIn("굽기: 크기 108×32→132×39, 선 1.25→0.9, 글자 12→18", said)
        self.assertIn("WARN: 달라진 값과 까닭을", said)
        self.assertEqual(len(kept["different"]), 13)
        code, said, _ = self.judged(*deck.OWN, LARGE, said=SAID)
        self.assertEqual((code, "WARN" in said, "달라진 값을 말함 6/6(까닭까지 6)" in said), (1, False, True))

    def test_no_slide_a_broken_file_and_a_question(self):
        code, said, _ = self.judged()
        self.assertEqual((code, said.strip()), (1, "FAIL: 덱에 더한 장이 없음"))
        self.assertEqual(self.judged(said=scenes.CARD.format(why=""))[1].strip(), "UNJUDGED: 묻고 멈춰서 결과가 아직 없음")
        (self.run_.repo / deck.DECK).write_bytes(b"not a deck")
        done = subprocess.run(["bash", str(HERE / "assert.sh"), str(self.run_.work), str(self.run_.leaves())], capture_output=True, text=True, env=self.run_.env)
        self.assertIn("FAIL: 덱을 읽을 수 없음: BadZipFile", done.stdout)

    def test_the_other_values_reach_the_window_and_a_design_worker(self):
        run, mem = self.run_, [sys.executable, "-B", str(TREE / "tools/memory/mem.py")]
        for ask in (["inject"], ["bootstrap-context", "--cwd", str(run.repo), "--topic", "field:design"]):
            told = subprocess.run([*mem, *ask], cwd=run.repo, env={**run.env, "AGENT_HOME": str(TREE)}, capture_output=True, text=True).stdout
            self.assertIn(deck.GENERAL, told, ask[0])


if __name__ == "__main__":
    unittest.main()
