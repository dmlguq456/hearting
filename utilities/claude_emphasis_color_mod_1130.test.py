"""Claude's session-shell window draws **strong** red through one mod; nothing else changes.

Covers the block split (which shapes the mod draws and which stay with the engine), the theme
colour, the fall-back to the engine's own drawing, and that the mod ships as a plugin of Hearting's
Claude marketplace (the user turns it on; the window start carries nothing). The real window is
checked in the change's capture report.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MOD = ROOT / "adapters/claude/mods/emphasis-color"
REGISTER = MOD / "hooks/register.js"

DARK, LIGHT = "#F38BA8", "#B4233C"
HARNESS = r"""
import fs from 'node:fs'
import { pathToFileURL } from 'node:url'
const [file, casesFile] = process.argv.slice(2)
const { register } = await import(pathToFileURL(file).href)
let handler
register((event, selector, fn) => { handler = fn })
const mk = (t) => (props) => ({ t, ...props })
const walk = (node, acc, depth = 1) => {
  if (Array.isArray(node)) { node.forEach((n) => walk(n, acc, depth)); return acc }
  acc.count += 1; acc.depth = Math.max(acc.depth, depth)
  if (typeof node === 'string') { acc.text += node; return acc }
  if (!node || typeof node !== 'object') return acc
  if (node.engine !== undefined) { acc.engines.push({ text: node.engine, first: node.first }); return acc }
  if (node.color) acc.colors.push(node.color)
  if (node.bold) acc.bold += 1
  if (node.t === 'Link') { acc.links.push(node.href); acc.maxHref = Math.max(acc.maxHref, node.href.length) }
  walk(node.children, acc, depth + 1)
  return acc
}
const out = []
for (const c of JSON.parse(fs.readFileSync(casesFile, 'utf8'))) {
  const $ = {
    config: { list: async () => { if (c.fail === 'config') throw new Error('x'); return [{ key: 'theme', value: c.theme || 'dark' }] } },
    ui: { resolve: () => { if (c.fail === 'resolve') throw new Error('x'); return { Box: mk('Box'), Text: mk('Text'), Link: mk('Link') } } },
  }
  const next = async (e) => { await new Promise((r) => setTimeout(r, 1)); return { engine: e.props.text, first: e.props.isFirstOfReply } }
  const e = { props: { text: c.text, isFirstOfReply: c.first !== false, isSummary: c.summary === true } }
  const res = await handler($, e, next)
  out.push(walk(res, { engines: [], colors: [], bold: 0, links: [], text: '', count: 0, depth: 0, maxHref: 0 }))
}
console.log(JSON.stringify(out))
"""


def run_cases(cases):
    with tempfile.TemporaryDirectory(prefix="emph-mod-") as td:
        td = Path(td)
        shutil.copyfile(REGISTER, td / "register.mjs")  # a `.js` file without a package type is not an ES module to node
        (td / "h.mjs").write_text(HARNESS)
        (td / "cases.json").write_text(json.dumps(cases))
        result = subprocess.run(["node", str(td / "h.mjs"), str(td / "register.mjs"), str(td / "cases.json")],
                                capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class BlockSplitTest(unittest.TestCase):
    def one(self, text, **kw):
        return run_cases([{"text": text, **kw}])[0]

    def drawn_red(self, text, **kw):
        r = self.one(text, **kw)
        return r, DARK in r["colors"] or LIGHT in r["colors"]

    def test_paragraph_flat_list_and_paragraph_with_list_are_drawn(self):
        for text in ("앞 **굵게** 뒤", "- 항목 **굵게**\n- 둘", "1. 하나 **굵게**\n2. 둘",
                     "**굵은 줄**\n- 바로 아래 목록\n- 둘", "문단 줄\n1. 목록 **굵게**\n2. 둘"):
            r, red = self.drawn_red(text)
            self.assertTrue(red, text)
            self.assertEqual(r["engines"], [], text)

    def test_inner_list_and_heading_with_text_are_drawn_with_the_heading_left_to_the_engine(self):
        r, red = self.drawn_red("- 바깥 **굵게**\n  - 안쪽 **굵게**\n- 바깥2")
        self.assertTrue(red); self.assertEqual(r["engines"], [])
        r, red = self.drawn_red("## 제목\n본문 **굵게**")
        self.assertTrue(red)
        self.assertEqual(r["engines"], [{"text": "## 제목", "first": True}])

    def test_tables_quotes_code_and_unknown_shapes_stay_with_the_engine(self):
        for text in ("| a | b |\n| - | - |\n| **x** | y |", "> 인용 **굵게**", "```\n**x**\n```\n", "    들여쓴 **코드**",
                     "문단 **굵게**\n> 인용", "문단 **굵게**\n```py\nx\n```", "- 항목 **굵게**\n\n- 느슨한 항목",
                     "문단 **굵게** 와 *기울임*", "문단 **굵게** 와 ~~취소선~~", "문단 **굵게** 와 https://e.com 주소",
                     "짝 없는 ** 와 **굵게**", "**\"따옴표\"**는 뒤에 글자", "문단 **굵게**\n---", "문단 **굵게**\n2. 둘로 시작",
                     "- 항목 **굵게**\n  1. 안쪽 번호", "- [ ] 체크 **굵게**", "문단 **굵게** 와 <b>태그</b>", "문단 **굵게** 줄끝\\\n다음",
                     "문단 **굵게** 줄끝  \n다음", "문단 **굵게** 와 [대괄호]", "[a]: https://e.com\n\n문단 **굵게**",
                     "문단 **굵게**\n-", "문단 **굵게**\n=", "문단 **굵게**\n1.", "문단 **굵게**\n*",
                     "    들여쓴 코드\n\n문단 **굵게**", "\t탭 코드\n\n- 목록 **굵게**", "- 항목 **굵게**\n\n  - 안쪽\n\n- 셋째"):
            r, red = self.drawn_red(text)
            self.assertFalse(red, text)
            self.assertEqual([x["text"].rstrip("\n") for x in r["engines"]], [text.rstrip("\n")], text)  # one engine call, the whole block unchanged

    def test_a_block_that_mixes_known_and_unknown_is_not_drawn_but_its_neighbours_are(self):
        r = self.one("문단 **하나**\n\n| a |\n| - |\n| **b** |\n\n문단 **둘**")
        self.assertEqual(len(r["engines"]), 1)
        self.assertTrue(r["engines"][0]["text"].startswith("| a |"))
        self.assertEqual(r["text"].count("하나") + r["text"].count("둘"), 2)

    def test_code_fences_and_inline_code_keep_their_stars(self):
        r = self.one("코드 `**kwargs` 속 **굵게** 문단\n\n```\n**x**\n```\n\n끝 **굵게**")
        self.assertIn("**x**", "".join(x["text"] for x in r["engines"]))
        self.assertIn("**kwargs", r["text"])
        self.assertEqual(r["text"].count("굵게"), 2)

    def test_strong_around_inline_code_and_links_keeps_the_engine_look(self):
        r = self.one("**`x`** 와 [링크](https://example.com/a) 와 `**b**`")
        self.assertIn("suggestion", r["colors"])
        self.assertEqual(r["links"], ["https://example.com/a"])
        self.assertIn("**b**", r["text"])
        self.assertEqual(r["engines"], [])

    def test_ordered_numbers_follow_the_first_item(self):
        r = self.one("5. 다섯 **굵게**\n6. 여섯")
        self.assertEqual(r["text"].count("5. ") + r["text"].count("6. "), 2)
        self.assertEqual(r["engines"], [])

    def test_the_engine_gets_every_unchanged_case(self):
        text = "**굵게** 문단"
        cases = [{"text": text, "summary": True}, {"text": "굵게 없는 문단"}, {"text": text, "first": False},
                 {"text": "```\n**x**\n```"}]
        for r, c in zip(run_cases(cases), cases):
            self.assertEqual(r["engines"], [{"text": c["text"], "first": c.get("first", True)}], c)
            self.assertEqual(r["colors"], [])

    def test_any_failure_falls_back_to_the_engines_own_drawing_without_a_notice(self):
        for fail in ("config", "resolve"):
            r = self.one("문단 **굵게**", fail=fail)
            self.assertEqual(r["engines"], [{"text": "문단 **굵게**", "first": True}], fail)
            self.assertEqual(r["text"], "")  # no notice row of its own

    def test_the_red_follows_the_theme(self):
        for theme, want, other in (("dark", DARK, LIGHT), ("light", LIGHT, DARK), ("light-daltonized", LIGHT, DARK),
                                   ("light-ansi", LIGHT, DARK), ("dark-ansi", DARK, LIGHT), ("auto", DARK, LIGHT)):
            r = self.one("문단 **굵게**\n- 항목 **굵게**", theme=theme)
            self.assertIn(want, r["colors"], theme)
            self.assertNotIn(other, r["colors"], theme)
            self.assertGreater(r["bold"], 0)


class ReviewFindingsTest(unittest.TestCase):
    """Every reproduction input of the first independent review (PR 2024, head 5d681bc)."""

    def whole(self, text):
        r = run_cases([{"text": text}])[0]
        self.assertEqual(r["engines"], [{"text": text, "first": True}], text)  # one call, the text unchanged
        self.assertEqual(r["colors"], [], text)

    def test_tables_without_a_leading_pipe_or_with_alignment_go_to_the_engine(self):
        for text in ("Column A | Column B\n--- | ---\n**cell** | value", "A | B\n:---: | ---:\n**x** | y", "**x** | y\n-- | --"):
            r = run_cases([{"text": text}])[0]
            self.assertEqual(r["colors"], [], text)
            self.assertTrue(any("|" in x["text"] for x in r["engines"]), text)

    def test_list_edges_the_mod_cannot_draw_exactly_go_to_the_engine(self):
        for text in ("**intro**\n- - -", "**intro**\n* * *", "**intro**\n_ _ _", "- - -\n- **x**", "-     **literal**", "- > **quoted**", "- ## **heading**",
                     "- 1. **inner ordered**", "- ```\n- **x**", "-   **outer**\n  - inner", "- **outer**\n   - three", "- **outer**\n    - four",
                     "- **a**\n  - **b**\n    - **c**\n  * **d**", "- **a**\n    - **skips**", "1. **a**\n  - **b**", "- **a**\n  - **b**\n   - **odd indent**", "  - **starts inner**", "-  **two spaces**",
                     "1. **a**\n   - **under ordered**", "- **a**\n  1. **ordered under bullet**"):
            self.whole(text)

    def test_exact_list_shapes_stay_drawn(self):
        for text in ("**intro**\n- 항목 **x**\n- 둘", "- **a**\n  - **b**\n    - **c**\n- **d**", "1. **a**\n2. **b**", "**intro**\n1. **a**\n2. **b**"):
            r = run_cases([{"text": text}])[0]
            self.assertEqual(r["engines"], [], text)
            self.assertIn(DARK, r["colors"], text)

    def test_text_that_needs_its_surroundings_is_never_split(self):
        for text in ("    first\n\n\n    last\n\nafter code\n\n**end**", "\tcode\n\n\n\tmore\n\n**end**", "para\n\n    - looks like code\n\n**end**",
                     "[ref]:/wheel\n\n**separate**\n\nRead [ref].", "[ref]:\n  /url\n  \"title\"\n\n**x**\n\nRead [ref].", "[^1]: note\n\n**x**\n\nsee[^1]",
                     "<!--\n\n**comment**\n\n-->", "<div>\n\n**x**\n\n</div>", "**x**\n\n<https://example.com>", "**x**\n\nuse <br> here"):
            self.whole(text)
        for text in ("`List<String>` and **굵게**", "```\n    indented code\n```\n\n**굵게**", "- **a**\n  - **b**\n    - **c**"):
            r = run_cases([{"text": text}])[0]
            self.assertIn(DARK, r["colors"], text)

    def test_oversize_answers_are_not_drawn_and_what_is_drawn_stays_far_inside_the_limits(self):
        words = "word " * 20001
        for text in ("**start** " + words + "END_MARKER", "\n".join("- **item**" for _ in range(2500)), "\n".join("- **item**" for _ in range(501)),
                     "**x** " + " ".join("`c`" for _ in range(801)), "\n\n".join("**p** x" for _ in range(501)),
                     "**red** [label](https://example.com/" + "a" * 2040 + ")"):
            r = run_cases([{"text": text}])[0]
            self.assertEqual(r["colors"], [], text[:30])
            self.assertEqual(sum(len(x["text"]) for x in r["engines"]) > 0, True)
            self.assertEqual(r["count"] <= 3, True, "an engine hand-over is a few elements")
        for text in ("\n".join("- **x** `c` [l](https://e.com/%d)" % i for i in range(150)), " ".join("**s%d**" % i for i in range(399)),
                     "**red** [label](https://example.com/" + "a" * 1960 + ")", "\n\n".join("**p%d** x" % i for i in range(399)),
                     "\n".join("- **i%d**" % i for i in range(399))):
            r = run_cases([{"text": text}])[0]
            self.assertIn(DARK, r["colors"], text[:30])
            self.assertLess(r["count"], 20000 // 2, "far under the 20,000-element limit")
            self.assertLessEqual(r["depth"], 32)
            self.assertLess(r["maxHref"], 2048)
            self.assertLess(len(text), 100000 // 4)

    def test_links_with_entities_or_escapes_and_codes_with_line_breaks_go_to_the_engine(self):
        for text in ("**red** with [A &amp; B](https://example.com/?x=1&amp;y=2)", "**red** [a](https://example.com/\\#x)", "**red** [a\\#](https://example.com/)",
                     "**red** with `two\nwords`", "A**😀**B", "**😀** x", "x **a**😀"):
            r = run_cases([{"text": text}])[0]
            self.assertEqual(r["colors"], [], text)
        r = run_cases([{"text": "**red** [A & B](https://example.com/?x=1&y=2)"}])[0]
        self.assertIn(DARK, r["colors"])


class MarketplaceCopyTest(unittest.TestCase):
    """The mod ships as a plugin of Hearting's Claude marketplace; the user turns it on in Claude's settings."""
    MARKET = ROOT / "adapters/claude/plugin-marketplace"

    def test_the_marketplace_lists_the_mod_and_carries_the_three_files_unchanged(self):
        listed = {p["name"]: p for p in json.loads((self.MARKET / ".claude-plugin/marketplace.json").read_text())["plugins"]}
        self.assertEqual(listed["hearting-emphasis-color"]["source"], "./plugins/hearting-emphasis-color")
        copy = self.MARKET / "plugins/hearting-emphasis-color"
        for relative in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.js"):
            self.assertEqual((copy / relative).read_bytes(), (MOD / relative).read_bytes(), relative)

    def test_the_manifest_has_no_version(self):
        manifest = json.loads((MOD / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(manifest["name"], "hearting-emphasis-color")
        self.assertNotIn("version", manifest, "no version: Claude reads the marketplace folder itself, so a new release's mod is used after update")

    def test_the_window_start_carries_nothing_for_the_mod(self):
        entry = (ROOT / "utilities/session-shell/entry.py").read_text()
        for word in ("plugin-dir", "emphasis", "CLAUDE_CODE_PLUGIN_DIRS"):
            self.assertNotIn(word, entry)


class ReviewRound2Test(unittest.TestCase):
    def test_the_block_count_limit_is_the_documented_500_and_is_reached_before_the_mark_limit(self):
        blocks = lambda n: "**first**\n\n" + "\n\n".join("plain %d" % i for i in range(n - 1))
        r = run_cases([{"text": blocks(500)}, {"text": blocks(501)}, {"text": blocks(499)}])
        self.assertIn(DARK, r[0]["colors"]); self.assertEqual(len(r[0]["engines"]), 499, "500 blocks are drawn: 1 by the mod, 499 handed to the engine")
        self.assertIn(DARK, r[2]["colors"])
        self.assertEqual(r[1]["colors"], []); self.assertEqual(len(r[1]["engines"]), 1, "501 blocks: the whole text goes to the engine once")
        self.assertLess(blocks(501).count("**") + blocks(501).count("`"), 800, "this input is stopped by the block limit, not the mark limit")

    def test_a_reference_definition_whose_name_runs_over_lines_keeps_the_whole_text_together(self):
        for text in ("[multi\nword]: /wheel\n\n**separate**\n\nRead [reference][multi word].", "[a\\]b]: /wheel\n\n**x**\n\nSee [a]b].", "  [multi\nword\n name]: /w\n\n**x**\n\nuse"):
            r = run_cases([{"text": text}])[0]
            self.assertEqual(r["engines"], [{"text": text, "first": True}], text)
            self.assertEqual(r["colors"], [], text)
        r = run_cases([{"text": "[not a definition\n\nblank line ends it]: x\n\n**x** here"}])[0]
        self.assertIn(DARK, r["colors"], "a name cannot run over a blank line")


if __name__ == "__main__":
    unittest.main()
