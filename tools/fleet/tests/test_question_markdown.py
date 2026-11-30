"""Question Markdown through Python rows, Fleet cells, and the shell popup's ANSI painter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = Path(__file__).resolve().parents[2] / "run-tests.py"
    os.execv(sys.executable, [sys.executable, str(runner), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from tools.fleet.explorer.grid import cell_width
from tools.fleet.explorer.question_markdown import question_rows
from tools.fleet.palette import style_components

ROOT = Path(__file__).resolve().parents[3]
SHELL = ROOT / "utilities" / "session-shell"
PROMPT = "비 온 뒤 **어느 길부터** 정비할까요?"
SOURCE = """비 온 뒤 **어느 길부터** 정비할까요?
***먼저*** 확인하고 **~~옛 계획~~과 *새 길***을 구분해요.
**한 줄의
다음 줄**도 굵어요.

# 안내
## 동선
> 정문에서 출발해요.

3. 이 길에서 많이 쓰는 긴 이름을 안내문에 적어요.
   - 연못도 살펴요.

링크는 [가이드](https://example.org/a(b))와 docs/trail.md입니다.
닫히지 않은 **표시, \\*리터럴\\*과 ``a \\* | b``.

```text
  **bold** | _tilt_ | ~~old~~
```
---
"""
TABLE = """| 구간 | 현재 | 제안 | 차이 | 작업 메모 |
| --- | --- | ---: | --- | --- |
| 동문 | 126 m | 38 m | −88 m | 굽은길미끄럼방지판설치하고바닥표시남기기 |
| 연못 | 9 m | 4 m | −5 m | Café 앞 표지판 |
"""


def plain(rows):
    return ["".join(text for text, _key in row) for row in rows]


class Markdown(unittest.TestCase):
    def test_blocks_and_stacked_inline_attributes_keep_authored_lines(self):
        rows = question_rows(SOURCE, 76)
        lines = plain(rows)
        self.assertEqual(lines[:5], ["비 온 뒤 어느 길부터 정비할까요?", "",
                                    "먼저 확인하고 옛 계획과 새 길을 구분해요.", "한 줄의", "다음 줄도 굵어요."])
        styles = {text: style_components(key) for row in rows for text, key in row}
        self.assertTrue(all(style_components(key)["bold"] for _text, key in rows[0]))
        self.assertTrue(styles["먼저"]["italic"] and styles["먼저"]["bold"])
        self.assertTrue(styles["옛 계획"]["strike"] and styles["옛 계획"]["bold"])
        self.assertTrue(styles["새 길"]["italic"] and styles["새 길"]["bold"])
        self.assertTrue(styles["한 줄의"]["bold"] and styles["다음 줄"]["bold"])
        self.assertIn("│ 정문에서 출발해요.", lines)
        self.assertIn("   ◦ 연못도 살펴요.", lines)
        self.assertIn("가이드 (https://example.org/a(b))", "\n".join(lines))
        self.assertTrue(styles["docs/trail.md"]["code"] and styles["가이드 (https://example.org/a(b))"]["underline"])
        self.assertIn("닫히지 않은 **표시, *리터럴*과 a \\* | b.", lines)
        self.assertIn("│   **bold** | _tilt_ | ~~old~~", lines)
        self.assertEqual(lines[-1], "─" * 76)
        self.assertEqual(len({styles["안내"]["foreground"], styles["동선"]["foreground"],
                              styles["먼저"]["foreground"]}), 3)
        wrapped = plain(question_rows("3. 이 길에서 많이 쓰는 긴 이름을 안내문에 적어요.", 20))
        self.assertTrue(all(line.startswith("   ") for line in wrapped[1:]))

    def test_incomplete_fence_and_inline_markers_keep_their_text(self):
        self.assertEqual(plain(question_rows("**열린 _표시 `코드", 40)), ["**열린 _표시 `코드"])
        self.assertEqual(plain(question_rows("~~~text\n**그대로** | _표시_", 40)),
                         ["│ ~~~text", "│ **그대로** | _표시_"])
        self.assertEqual(plain(question_rows("    - **이대로**", 40)), ["│ - **이대로**"])

    def test_combined_styles_end_before_a_particle(self):
        (row,) = question_rows("**~~옛 안~~**을 구분해요.", 40)
        self.assertEqual(plain([row]), ["옛 안을 구분해요."])
        struck = style_components(row[0][1])
        self.assertTrue(struck["strike"] and struck["bold"])
        self.assertFalse(style_components(row[1][1])["bold"])

    def test_a_terminal_control_keeps_the_existing_space(self):
        self.assertEqual(plain(question_rows("질문 본문 \u009b7m뒤 글", 40)), ["질문 본문  7m뒤 글"])

    def test_table_boxes_and_folded_fields_keep_numbers_and_units(self):
        boxed = plain(question_rows(TABLE, 44))
        self.assertTrue(boxed[0].startswith("┌") and boxed[-1].endswith("┘"))
        self.assertTrue(all(cell_width(line) <= 44 for line in boxed))
        first = next(line for line in boxed if "126 m" in line)
        last = next(line for line in boxed if "9 m" in line)
        self.assertEqual(cell_width(first[:first.index("126 m") + 5]), cell_width(last[:last.index("9 m") + 3]))
        self.assertIn("굽은길미끄럼방지판설치하고바닥표시남기기",
                      "".join(row.split("│")[-2].strip() for row in boxed if row.startswith("│")))
        folded = plain(question_rows(TABLE, 28))
        self.assertTrue(all(cell_width(line) <= 28 for line in folded))
        text = "\n".join(folded)
        self.assertLess(text.index("동문 · 차이: −88 m"), text.index("동문 · 작업 메모:"))
        self.assertLess(text.index("동문 · 작업 메모:"), text.index("연못 · 차이: −5 m"))
        self.assertEqual(" ".join(text.split("연못 · 작업 메모:")[1].split()), "Café 앞 표지판")

    def test_fleet_detail_keeps_the_cells_and_raw_choice_hits(self):
        from tools.fleet.explorer.grid import CellGrid
        from tools.fleet.explorer.state import NavState
        from tools.fleet.explorer.tables import _question_body

        spec = {"id": "trail", "question": SOURCE + TABLE,
                "choices": [{"label": "~~옛 길~~", "value": "east-id"}, "연못"], "recommended": 0}
        envelope = {"id": "synthetic", "state": "open", "kind": "question", "harness": "codex",
                    "support": {"supported": True}, "detail": {"questions": [spec]},
                    "native_ref": {"transport": "fixture", "epoch": 1}}
        grid = CellGrid(90, 50)
        _question_body(grid, {}, {"detail": envelope, "state": "open"}, NavState(), 0, 90, 49, 0, None)
        self.assertIn("e\u0301", "\n".join(grid.rows_text()))
        cells = [cell for row in grid.cells for cell in row]
        self.assertTrue(any(glyph == "먼" and style_components(key).get("italic") for glyph, key, _ in cells))
        self.assertTrue(any(glyph == "옛" and style_components(key).get("strike") for glyph, key, _ in cells))
        self.assertEqual([hit.action for hit in grid.hits if hit.action[:1] == ("question.choice",)],
                         [("question.choice", "trail", "east-id"), ("question.choice", "trail", "연못")])
        self.assertEqual(spec["choices"][0], {"label": "~~옛 길~~", "value": "east-id"})


JS = r"""
const assert=require('node:assert/strict'), fs=require('node:fs');
const [root]=process.argv.slice(1), input=JSON.parse(fs.readFileSync(0,'utf8'));
const panel=require(root+'/panel-view.cjs'), create=require(root+'/block-input.cjs');
const {cellAttr}=require(root+'/succession.cjs');
const flags=part=>cellAttr(part).split(';').map(Number);
const check=(part,...sgr)=>{assert(part);assert(sgr.every(n=>flags(part).includes(n)),part);};
(async()=>{
  for(const {item, model, styles, labels} of input){
    let sent;
    const editor=create({changed(){},action(){assert.fail('display invoked an input action');},
      answer:async request=>{sent=request;return {state:'submitted'};}});
    editor.update([item],'',{styles,labels});
    const summary=editor.summary();
    assert.equal(summary.waits[0].line.map(p=>p.text).join(''),'먼저 어느 길부터 정비할까요?');
    const preview=panel.render({width:66,height:20,side:true,model,state:'blocked',harness:'claude',
      brief:()=>editor.summary(),sections:{labels},background:'dark'});
    check(preview.rows.flat().find(p=>p.text==='먼저'),1,3);
    assert(!preview.rows.flat().some(p=>p.text.includes('기존 선택')));
    editor.enter();editor.choose(0);
    const [title,...body]=editor.detail({columns:76,budget:30});
    const rendered=panel.popup({cols:84,rows:34,kind:'question',title,body,model,background:'dark'});
    const parts=rendered.rows.flat();
    check(parts.find(p=>p.text==='먼저'),1,3);
    check(parts.find(p=>p.text==='기존 선택'),1,3,9);
    check(parts.find(p=>p.text==='이전 안내'),9);
    const tip=parts.find(p=>p.role==='choice-recommendation');
    assert(tip&&!tip.bold);
    assert(model.no_color?tip.dim:tip.foreground===panel.FACES.dark.popupFloor);
    if(model.no_color){
      const code=parts.find(p=>p.text==='read-marker');
      check(code,4);
      assert(code.foreground===null);
    }
    assert(rendered.hits.some(h=>h.action==='answer-choice:0'));
    editor.input(Buffer.from('\r')); await new Promise(resolve=>setImmediate(resolve));
    assert.deepEqual(sent.answers.trail,['raw-east-id']);
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
"""


class Shell(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the shell renderer")
    def test_popup_ansi_panel_preview_and_choice_values(self):
        sys.path[:0] = [str(ROOT / name) for name in ("tools", "utilities")]
        from fleet.palette import style_components as paint
        from fleet.session_block import question_presentations
        from session_shell import block_labels, styled_parts

        inputs = []
        for no_color in (False, True):
            raw = {"id": "trail", "question": "***먼저*** 어느 길부터 정비할까요?\n\n`read-marker`를 살펴요.",
                   "choices": [{"label": "~~*기존 선택*~~", "value": "raw-east-id"}, "연못"],
                   "descriptions": ["~~이전 안내~~를 거둬요.", ""], "recommended": 0, "free_text": True}
            item = {"id": "fixture", "revision": "a" * 64, "answerable": True,
                    "request_state": "open", "questions": [raw]}
            question_presentations([item], 80, brief_columns=62)
            def styled(parts):
                return styled_parts(parts, no_color=no_color)
            for key, value in raw["display"].items():
                raw["display"][key] = styled(value) if key in ("head", "brief_line") else [styled(row) for row in value]
            keys = ("loc_repo", "dim", "g_blocked", "lvl_g")
            styles = {key: paint(key, no_color=no_color) for key in keys}
            inputs.append({"item": item, "model": {"styles": styles, "colors": 256, "no_color": no_color},
                           "styles": styles, "labels": block_labels(80)})
        result = subprocess.run(["node", "-e", JS, str(SHELL)], input=json.dumps(inputs),
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
