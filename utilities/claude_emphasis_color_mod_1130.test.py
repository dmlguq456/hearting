"""Claude's session-shell window draws **strong** red through one mod; nothing else changes.

Covers the block split (which shapes the mod draws and which stay with the engine), the theme
colour, the fall-back to the engine's own drawing, and that the mod ships as the one plugin of its
own marketplace, `hearting-mods` (the user turns it on; the window start carries nothing; it reaches
every Claude process that reads the same Claude settings, not only the session shell window). The
real window is checked in the change's capture report.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import textwrap
import unittest
from unittest import mock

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
    """The mod ships as the one plugin of its own marketplace `hearting-mods`; the user turns it on in Claude's settings."""
    MARKET = ROOT / "adapters/claude/mods-marketplace"
    FILES = (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.js")

    def test_the_marketplace_is_named_hearting_mods_and_lists_only_the_mod(self):
        market = json.loads((self.MARKET / ".claude-plugin/marketplace.json").read_text())
        self.assertEqual(market["name"], "hearting-mods")
        self.assertEqual([(p["name"], p["source"]) for p in market["plugins"]],
                         [("hearting-emphasis-color", "./plugins/hearting-emphasis-color")])
        self.assertEqual(market["plugins"][0]["description"], json.loads((MOD / ".claude-plugin/plugin.json").read_text())["description"])

    def test_the_copy_carries_the_three_files_unchanged_and_nothing_else(self):
        copy = self.MARKET / "plugins/hearting-emphasis-color"
        for relative in self.FILES:
            self.assertEqual((copy / relative).read_bytes(), (MOD / relative).read_bytes(), relative)
        found = sorted(str(p.relative_to(copy)) for p in copy.rglob("*") if p.is_file() and p.suffix != ".pyc")
        self.assertEqual(found, sorted(self.FILES))

    def test_the_hearting_claude_marketplace_no_longer_carries_the_mod(self):
        old = ROOT / "adapters/claude/plugin-marketplace"
        market = json.loads((old / ".claude-plugin/marketplace.json").read_text())
        self.assertEqual(market["name"], "hearting")
        self.assertEqual([p["name"] for p in market["plugins"]], ["hearting-claude"])
        self.assertFalse((old / "plugins/hearting-emphasis-color").exists())

    def test_the_manifest_has_no_version(self):
        manifest = json.loads((MOD / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(manifest["name"], "hearting-emphasis-color")
        self.assertNotIn("version", manifest, "no version: Claude reads the marketplace folder itself, so a new release's mod is used after update")
        self.assertNotIn("window", manifest["description"], "the mod reaches every Claude process on the same settings, not only the window")

    def test_the_window_start_carries_nothing_for_the_mod(self):
        entry = (ROOT / "utilities/session-shell/entry.py").read_text()
        for word in ("plugin-dir", "emphasis", "CLAUDE_CODE_PLUGIN_DIRS"):
            self.assertNotIn(word, entry)


class GeneratorTest(unittest.TestCase):
    """`sync-native-plugin.py` on a scratch copy of the generator: a link or stray file is stale, and a failed copy never leaves a listed half-plugin."""
    GENERATOR = ROOT / "adapters/claude/bin/sync-native-plugin.py"

    def load(self, base):
        # load the real generator, then point its folders at a scratch copy of the mod source
        import importlib.util
        shutil.copytree(MOD, base / "adapters/claude/mods/emphasis-color")
        spec = importlib.util.spec_from_file_location("sync_native_plugin_scratch", self.GENERATOR)
        module = importlib.util.module_from_spec(spec)
        dont_write, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            spec.loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = dont_write
        module.ROOT = base
        module.MOD_SOURCE = base / "adapters/claude/mods/emphasis-color"
        module.MOD_MARKET_ROOT = base / "adapters/claude/mods-marketplace"
        module.MOD_MARKETPLACE = module.MOD_MARKET_ROOT / ".claude-plugin/marketplace.json"
        module.MOD_ROOT = module.MOD_MARKET_ROOT / "plugins" / module.MOD_NAME
        return module

    def stale(self, module):
        stale = []
        module.check_mod(stale)
        return stale

    def test_check_rejects_links_and_unexpected_files_but_not_bytecode(self):
        with tempfile.TemporaryDirectory(prefix="emph-gen-") as td:
            base = Path(td)
            module = self.load(base)
            module.sync_mod()
            self.assertEqual(self.stale(module), [])
            plugin = module.MOD_ROOT
            (plugin / "hooks/__pycache__").mkdir()
            (plugin / "hooks/__pycache__/x.cpython-312.pyc").write_bytes(b"x")
            (plugin / "hooks/register.pyc").write_bytes(b"x")
            self.assertEqual(self.stale(module), [], "a bytecode cache is not stale")
            # a link in place of one of the three files, even one with the same bytes
            register = plugin / "hooks/register.js"
            real = base / "real.js"
            real.write_bytes(register.read_bytes())
            register.unlink(); register.symlink_to(real)
            self.assertTrue(any(item.endswith("hooks/register.js") for item in self.stale(module)))
            register.unlink(); shutil.copy2(real, register)
            self.assertEqual(self.stale(module), [])
            # an unexpected link or file
            (plugin / "hooks/extra-link").symlink_to(real)
            self.assertTrue(any(item.endswith("hooks/extra-link") for item in self.stale(module)))
            (plugin / "hooks/extra-link").unlink()
            (plugin / "extra.txt").write_text("x")
            self.assertTrue(any(item.endswith("extra.txt") for item in self.stale(module)))
            (plugin / "extra.txt").unlink()
            # a linked folder and a linked list
            moved = base / "moved"
            (plugin / "hooks").rename(moved); (plugin / "hooks").symlink_to(moved)
            self.assertTrue(self.stale(module))
            (plugin / "hooks").unlink(); moved.rename(plugin / "hooks")
            self.assertEqual(self.stale(module), [])
            # a link named like the bytecode cache and a FIFO are stale too
            (plugin / "hooks/__pycache__").rename(base / "cache"); (plugin / "hooks/__pycache__").symlink_to(base / "cache")
            self.assertTrue(any(item.endswith("hooks/__pycache__") for item in self.stale(module)))
            (plugin / "hooks/__pycache__").unlink()
            os.mkfifo(plugin / "hooks/pipe")
            self.assertTrue(any(item.endswith("hooks/pipe") for item in self.stale(module)))
            (plugin / "hooks/pipe").unlink()
            listing = module.MOD_MARKETPLACE
            saved = listing.read_bytes()
            listing.unlink(); listing.symlink_to(base / "list.json"); (base / "list.json").write_bytes(saved)
            self.assertTrue(any(item.endswith("marketplace.json") for item in self.stale(module)))
            listing.unlink(); listing.mkdir()
            self.assertTrue(any(item.endswith("marketplace.json") for item in self.stale(module)), "a folder in the list's place is stale, not an error")

    def files(self, module):
        """Every file under the marketplace, with the `.new.`/`.old.` folders' names, so a leftover shows."""
        listed = {str(p.relative_to(module.MOD_MARKET_ROOT)): p.read_bytes() for p in module.MOD_MARKET_ROOT.rglob("*") if p.is_file()}
        return listed, sorted(p.name for p in module.MOD_ROOT.parent.iterdir())

    def failing_move_into_place(self, module, restore_too):
        real = os.replace
        def replace(src, dst):
            if Path(dst) == module.MOD_ROOT and (restore_too or ".new." in Path(src).name):
                raise PermissionError("read-only folder")
            return real(src, dst)
        return mock.patch.object(module.os, "replace", replace)

    def test_a_linked_marketplace_folder_is_refused_before_anything_is_written(self):
        for folder in ("", ".claude-plugin", "plugins"):
            with self.subTest(folder=folder or "root"), tempfile.TemporaryDirectory(prefix="emph-gen-") as td:
                base = Path(td)
                module = self.load(base)
                other = base / "other"
                other.mkdir(); (other / "theirs.json").write_text("theirs\n")
                link = module.MOD_MARKET_ROOT / folder
                link.parent.mkdir(parents=True, exist_ok=True); link.symlink_to(other)
                with self.assertRaises(SystemExit):
                    module.sync_mod()
                self.assertEqual([(p.name, p.read_text()) for p in other.iterdir()], [("theirs.json", "theirs\n")])

    def test_a_failed_last_move_puts_the_old_plugin_back_and_a_failed_restore_keeps_it_for_the_next_run(self):
        with tempfile.TemporaryDirectory(prefix="emph-gen-") as td:
            module = self.load(Path(td))
            module.sync_mod()
            old = self.files(module)
            (module.MOD_SOURCE / "hooks/register.js").write_text("changed\n")
            with self.failing_move_into_place(module, restore_too=False), self.assertRaises(PermissionError):
                module.sync_mod()
            self.assertEqual(self.files(module), old, "the old plugin is back in place; no .new./.old. folder is left")
            with self.failing_move_into_place(module, restore_too=True), self.assertRaises(PermissionError), \
                    mock.patch("sys.stderr"):
                module.sync_mod()
            self.assertFalse(module.MOD_ROOT.exists())
            kept = [name for name in self.files(module)[1] if ".old." in name]
            self.assertEqual(len(kept), 1, "the old copy stays in its .old. folder when it cannot go back")
            self.assertEqual((module.MOD_ROOT.parent / kept[0] / module.MOD_NAME / "hooks/register.js").read_bytes(),
                             old[0]["plugins/hearting-emphasis-color/hooks/register.js"])
            module.sync_mod()
            self.assertEqual(self.stale(module), [])
            self.assertEqual(self.files(module)[1], [module.MOD_NAME])

    def test_a_run_killed_between_the_two_moves_is_taken_back_by_the_next_run(self):
        child = textwrap.dedent("""
            import importlib.util, os, signal, sys
            from pathlib import Path
            base, generator = Path(sys.argv[1]), sys.argv[2]
            spec = importlib.util.spec_from_file_location("g", generator)
            g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)
            g.ROOT, g.MOD_SOURCE, g.MOD_MARKET_ROOT = base, base / "adapters/claude/mods/emphasis-color", base / "adapters/claude/mods-marketplace"
            g.MOD_MARKETPLACE, g.MOD_ROOT = g.MOD_MARKET_ROOT / ".claude-plugin/marketplace.json", g.MOD_MARKET_ROOT / "plugins" / g.MOD_NAME
            real = os.replace
            def replace(src, dst):
                if Path(dst) == g.MOD_ROOT:
                    os.kill(os.getpid(), signal.SIGKILL)
                return real(src, dst)
            os.replace = replace
            g.sync_mod()
        """)
        with tempfile.TemporaryDirectory(prefix="emph-gen-") as td:
            base = Path(td)
            module = self.load(base)
            module.sync_mod()
            old = self.files(module)
            (module.MOD_SOURCE / "hooks/register.js").write_text("changed\n")
            killed = subprocess.run([sys.executable, "-B", "-c", child, str(base), str(self.GENERATOR)], capture_output=True, timeout=60)
            self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
            self.assertFalse(module.MOD_ROOT.exists())
            self.assertEqual(sorted(name.split(".")[2] for name in self.files(module)[1]), ["new", "old"])
            # the next run puts the old copy back before anything else, so its own failure still leaves it
            with mock.patch.object(module.shutil, "copy2", side_effect=OSError("disk full")), self.assertRaises(OSError):
                module.sync_mod()
            self.assertEqual(self.files(module), old)
            module.sync_mod()
            self.assertEqual(self.stale(module), [])
            self.assertEqual(self.files(module)[1], [module.MOD_NAME])

    def test_a_failed_copy_leaves_the_old_plugin_and_the_list_alone(self):
        with tempfile.TemporaryDirectory(prefix="emph-gen-") as td:
            base = Path(td)
            module = self.load(base)
            module.sync_mod()
            before = {p: p.read_bytes() for p in module.MOD_MARKET_ROOT.rglob("*") if p.is_file()}
            (module.MOD_SOURCE / "hooks/register.js").write_text("changed\n")
            real_copy = module.shutil.copy2
            calls = []
            def failing(src, dst, *a, **k):
                calls.append(dst)
                if len(calls) == 2:
                    raise OSError("disk full")
                return real_copy(src, dst, *a, **k)
            module.shutil.copy2 = failing
            with self.assertRaises(OSError):
                module.sync_mod()
            module.shutil.copy2 = real_copy
            after = {p: p.read_bytes() for p in module.MOD_MARKET_ROOT.rglob("*") if p.is_file()}
            self.assertEqual(after, before, "the old plugin and the list stay as they were; no staging folder is left")
            self.assertEqual(sorted(p.name for p in module.MOD_ROOT.parent.iterdir()), ["hearting-emphasis-color"])

    def test_the_list_is_written_after_the_plugin_is_in_place(self):
        with tempfile.TemporaryDirectory(prefix="emph-gen-") as td:
            module = self.load(Path(td))
            order = []
            real_write, real_replace = module.write_json, module.os.replace
            module.write_json = lambda path, payload: (order.append(("list", module.MOD_ROOT.is_dir() and (module.MOD_ROOT / "hooks/register.js").is_file())), real_write(path, payload))
            module.sync_mod()
            module.write_json = real_write
            self.assertEqual(order, [("list", True)], "the list entry is written only once the three files are in place")
            self.assertEqual(self.stale(module), [])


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
