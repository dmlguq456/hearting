"""Claude's session-shell window draws **strong** red through one mod; nothing else changes.

Covers the block split (which shapes the mod draws and which stay with the engine), the theme
colour, the fall-back to the engine's own drawing, and how the window loads the mod (environment
only, appended, never for a worker). The real window is checked in the change's capture report.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
MOD = ROOT / "adapters/claude/mods/emphasis-color"
REGISTER = MOD / "hooks/register.js"
spec = importlib.util.spec_from_file_location("shell_claude_entry", ROOT / "utilities/session-shell/entry.py")
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)
import environment_inheritance

DARK, LIGHT = "#F38BA8", "#B4233C"
HARNESS = r"""
import fs from 'node:fs'
import { pathToFileURL } from 'node:url'
const [file, casesFile] = process.argv.slice(2)
const { register } = await import(pathToFileURL(file).href)
let handler
register((event, selector, fn) => { handler = fn })
const mk = (t) => (props) => ({ t, ...props })
const walk = (node, acc) => {
  if (Array.isArray(node)) { node.forEach((n) => walk(n, acc)); return acc }
  if (typeof node === 'string') { acc.text += node; return acc }
  if (!node || typeof node !== 'object') return acc
  if (node.engine !== undefined) { acc.engines.push({ text: node.engine, first: node.first }); return acc }
  if (node.color) acc.colors.push(node.color)
  if (node.bold) acc.bold += 1
  if (node.t === 'Link') acc.links.push(node.href)
  walk(node.children, acc)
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
  out.push(walk(res, { engines: [], colors: [], bold: 0, links: [], text: '' }))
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


class WindowLoadTest(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.TemporaryDirectory(prefix="emph-cache-")
        self.addCleanup(self.cache.cleanup)
        patcher = mock.patch.dict(entry.os.environ, {"XDG_CACHE_HOME": self.cache.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def staged(self, result):
        return Path(result["CLAUDE_CODE_PLUGIN_DIRS"].split(":")[-1])

    def test_the_claude_window_gets_a_staged_copy_of_the_mod_in_its_plugin_dirs(self):
        original = {"KEEP": "1"}
        result = entry.native_environment("claude", original)
        mod = self.staged(result)
        self.assertEqual(result["CLAUDE_CODE_PLUGIN_DIRS"], str(mod))
        self.assertEqual(original, {"KEEP": "1"}, "the caller's environment is unchanged")
        self.assertTrue(str(mod).startswith(self.cache.name), "never the release's own folder: Claude writes type files into a plugin folder")
        for name in entry.MOD_FILES:
            self.assertEqual((mod / name).read_bytes(), (MOD / name).read_bytes(), name)
        self.assertEqual(sorted(p.name for p in mod.parent.iterdir()), [mod.name], "no staging leftovers")

    def test_an_existing_value_is_kept_and_the_mod_appended_once(self):
        mine = "/home/u/plugins:/opt/other"
        appended = entry.native_environment("claude", {"CLAUDE_CODE_PLUGIN_DIRS": mine})
        mod = self.staged(appended)
        self.assertEqual(appended["CLAUDE_CODE_PLUGIN_DIRS"], f"{mine}:{mod}")
        again = {"CLAUDE_CODE_PLUGIN_DIRS": f"{mine}:{mod}"}
        self.assertIs(entry.native_environment("claude", again), again)
        only = {"CLAUDE_CODE_PLUGIN_DIRS": str(mod)}
        self.assertIs(entry.native_environment("claude", only), only)

    def test_only_claude_and_only_with_the_mod_present(self):
        for harness in ("codex", "opencode"):
            environment = {"CLAUDE_CODE_PLUGIN_DIRS": "/x"}
            self.assertEqual(entry.native_environment(harness, environment).get("CLAUDE_CODE_PLUGIN_DIRS"), "/x")
            self.assertNotIn("CLAUDE_CODE_PLUGIN_DIRS", entry.native_environment(harness, {}))
        with tempfile.TemporaryDirectory() as td, mock.patch.object(entry, "ROOT", Path(td)):
            self.assertEqual(entry.native_environment("claude", {}), {})
        with mock.patch.dict(entry.os.environ, {"XDG_CACHE_HOME": "/proc/none"}):
            self.assertEqual(entry.native_environment("claude", {}), {}, "a cache that cannot be written leaves the window without the mod")

    def test_no_worker_path_reaches_the_mod(self):
        # A headless/print start, a start without a terminal, and a start inside a window never call it.
        for args in (["-p", "x"], ["--print", "x"], ["--output-format", "json"], ["plugin", "list"]):
            self.assertFalse(entry.interactive("claude", args), args)
        seen = []
        with mock.patch.object(entry, "native_environment", side_effect=lambda *a: seen.append(a) or a[1]), \
                mock.patch.object(entry.os, "execvpe", side_effect=SystemExit(0)) as run, \
                mock.patch.dict(entry.os.environ, {"HEARTING_SHELL_SOCKET": "/x"}):
            with self.assertRaises(SystemExit):
                entry.main(["claude", "/bin/true"])
            self.assertEqual(seen, [])
            self.assertNotIn("CLAUDE_CODE_PLUGIN_DIRS", run.call_args.args[2])
        with mock.patch.object(entry, "native_environment", side_effect=lambda *a: seen.append(a) or a[1]), \
                mock.patch.object(entry.os, "execvpe", side_effect=SystemExit(0)), \
                mock.patch.object(entry.sys.stdin, "isatty", return_value=False, create=True):
            with self.assertRaises(SystemExit):
                entry.main(["claude", "/bin/true"])
            self.assertEqual(seen, [])

    def test_a_registered_worker_started_from_a_window_does_not_inherit_the_mod(self):
        staged = self.staged(entry.native_environment("claude", {"CLAUDE_CODE_PLUGIN_DIRS": "/home/u/plugins"}))
        window = {"CLAUDE_CODE_PLUGIN_DIRS": f"/home/u/plugins:{staged}:/opt/other", "KEEP": "1"}
        child = environment_inheritance.inherited_environment(window)
        self.assertEqual(child["CLAUDE_CODE_PLUGIN_DIRS"], "/home/u/plugins:/opt/other")
        self.assertEqual(environment_inheritance.inherited_environment({"CLAUDE_CODE_PLUGIN_DIRS": str(staged)}), {})
        self.assertEqual(environment_inheritance.inherited_environment({"KEEP": "1"}), {"KEEP": "1"})
        self.assertEqual(window["CLAUDE_CODE_PLUGIN_DIRS"], f"/home/u/plugins:{staged}:/opt/other")

    def test_the_pty_owner_hands_the_value_to_the_started_native_only(self):
        source = (ROOT / "utilities/session-shell/pty_owner.py").read_text()
        started = source.split("if mode==b'S':", 1)[1].split("command=wrapped", 1)[0]
        self.assertIn("CLAUDE_CODE_PLUGIN_DIRS", started)


if __name__ == "__main__":
    unittest.main()
