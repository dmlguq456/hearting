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


class WindowLoadTest(unittest.TestCase):
    """The window's native Claude is started with `--plugin-dir <cache copy>`; nothing else carries the mod."""
    USER = "/opt/team/session-shell/mods/emphasis-color-team-tools"

    def setUp(self):
        self.cache = tempfile.TemporaryDirectory(prefix="emph-cache-")
        self.addCleanup(self.cache.cleanup)
        patcher = mock.patch.dict(entry.os.environ, {"XDG_CACHE_HOME": self.cache.name, "CLAUDE_CODE_PLUGIN_DIRS": self.USER})
        patcher.start()
        self.addCleanup(patcher.stop)
        entry.os.environ.pop("HEARTING_SHELL_SOCKET", None)

    def folder(self):
        return Path(entry.window_mod())

    def start_window(self, args, **patches):
        """`entry.main` as a person's terminal start with a display; returns what the owner was asked to run."""
        sys.path.insert(0, str(ROOT / "utilities/session-shell"))
        import pty_owner
        seen = {}
        def fake_run(harness, original, wrapped, node, host, environment, directory, *rest):
            seen.update(original=original, wrapped=wrapped, environment=dict(environment), rest=rest)
            if patches.get("fail"):
                raise pty_owner.BeforeStartError("no display")
            return 0
        with mock.patch.object(entry.sys.stdin, "isatty", return_value=True, create=True), mock.patch.object(entry.sys.stdout, "isatty", return_value=True, create=True), \
                mock.patch.object(entry.session_shell, "policy", return_value=(True, "enabled")), mock.patch.object(entry.shutil, "which", return_value="/bin/node"), \
                mock.patch.object(entry.os, "get_terminal_size", return_value=os.terminal_size((100, 30))), mock.patch.object(pty_owner, "run", fake_run), \
                mock.patch.object(entry.os, "execvpe", side_effect=SystemExit(0)) as execvpe:
            try:
                seen["returned"] = entry.main(["claude", "/usr/bin/claude", *args])
            except SystemExit as exc:
                seen["exited"] = exc.code
            seen["execvpe"] = execvpe.call_args
        return seen

    def test_every_native_start_of_the_window_gets_the_argument_before_the_users_arguments(self):
        mod = self.folder()
        self.assertTrue(str(mod).startswith(self.cache.name), "never the release's own folder: Claude writes type files into a plugin folder")
        for name in entry.MOD_FILES:
            self.assertEqual((mod / name).read_bytes(), (MOD / name).read_bytes(), name)
        # first start, reopen (`--continue`, `--resume`, `-c`, `-r`), a prompt, other options: the same one place
        for args in ([], ["--continue"], ["-c"], ["--resume"], ["--resume", "5ab577ce"], ["-r", "x"], ["hello there"], ["--permission-mode", "bypassPermissions"], ["--model", "m", "--continue"]):
            before = dict(entry.os.environ)
            seen = self.start_window(args)
            self.assertEqual(seen["wrapped"], ["/usr/bin/claude", "--plugin-dir", str(mod), *args], args)
            self.assertEqual(seen["returned"], 0)
            self.assertEqual(seen["original"], ["/usr/bin/claude", *args], "the fallback start is the user's own command")
            self.assertEqual(seen["environment"].get("CLAUDE_CODE_PLUGIN_DIRS"), self.USER, "the user's value passes untouched")
            self.assertEqual(dict(entry.os.environ), before, "the variable is neither set nor changed")
        self.assertEqual(entry.wrapped_command("claude", [sys.executable, "script.py", "--continue"]), [sys.executable, "script.py", "--continue"], "only the claude command takes it")
        self.assertEqual(entry.wrapped_command("codex", ["/usr/bin/claude", "--continue"]), ["/usr/bin/claude", "--continue"])
        self.assertEqual(entry.wrapped_command("opencode", ["/usr/bin/claude"]), ["/usr/bin/claude"])
        self.assertEqual(sorted(p.name for p in mod.parent.iterdir()), [mod.name], "no staging leftovers")

    def test_the_fallback_start_and_a_herdr_restart_carry_no_argument(self):
        seen = self.start_window(["--continue"], fail=True)
        self.assertEqual(seen["execvpe"].args[:2], ("/usr/bin/claude", ["/usr/bin/claude", "--continue"]), "BeforeStartError -> the user's own command")
        self.assertEqual(seen["execvpe"].args[2]["CLAUDE_CODE_PLUGIN_DIRS"], self.USER)
        herdr = {"HERDR_ENV": "1", "HERDR_PANE_ID": "p", "HERDR_BIN_PATH": "/b", "HERDR_SOCKET_PATH": "/s"}
        with mock.patch.dict(entry.os.environ, herdr), mock.patch.object(entry.sys.stdin, "isatty", return_value=True, create=True), \
                mock.patch.object(entry.sys.stdout, "isatty", return_value=True, create=True), mock.patch.object(entry.session_shell, "policy", return_value=(True, "enabled")), \
                mock.patch.object(entry.shutil, "which", return_value="/bin/node"), mock.patch.object(entry.os, "get_terminal_size", return_value=os.terminal_size((100, 30))), \
                mock.patch.object(entry.os, "execve", side_effect=SystemExit(0)) as execve:
            with self.assertRaises(SystemExit):
                entry.main(["claude", "/usr/bin/claude", "--continue"])
        self.assertEqual(execve.call_args.args[1][-3:], ["claude", "/usr/bin/claude", "--continue"], "the restart re-enters with the user's arguments; the argument is added once, at the native start")

    def test_the_native_start_is_never_broken_when_the_mod_cannot_be_loaded(self):
        good = self.folder()
        # a read-only or impossible cache
        with mock.patch.dict(entry.os.environ, {"XDG_CACHE_HOME": "/proc/none"}):
            seen = self.start_window(["--continue"])
            self.assertEqual((seen["wrapped"], seen["returned"]), (["/usr/bin/claude", "--continue"], 0))
        # a damaged copy and a copy that is a link: this window starts without the mod and leaves them alone
        shutil.copytree(good, good.with_name("elsewhere"))
        for damage in ("register", "json", "missing", "link"):
            with tempfile.TemporaryDirectory(prefix="emph-cache-") as td, mock.patch.dict(entry.os.environ, {"XDG_CACHE_HOME": td}):
                copy = self.folder()
                if damage == "register":
                    (copy / "hooks/register.js").write_text("export function register(")
                elif damage == "json":
                    (copy / "hooks/hooks.json").write_text("{}")
                elif damage == "missing":
                    (copy / ".claude-plugin/plugin.json").unlink()
                else:
                    other = copy.with_name("real")
                    copy.rename(other)
                    copy.symlink_to(other)
                snapshot = {p: (p.read_bytes() if p.is_file() else None) for p in sorted(copy.parent.rglob("*"))}
                seen = self.start_window(["--resume"])
                self.assertEqual((seen["wrapped"], seen["returned"]), (["/usr/bin/claude", "--resume"], 0), damage)
                self.assertEqual({p: (p.read_bytes() if p.is_file() else None) for p in sorted(copy.parent.rglob("*"))}, snapshot, f"{damage}: the copy and the folder are left as they were")
                self.assertEqual([p.name for p in copy.parent.iterdir() if p.name.startswith(".stage-")], [])

    def test_a_release_switch_between_reading_the_script_and_its_helpers_cannot_break_the_start(self):
        # entry.py reads nothing from its release beyond what it read before this change.
        import ast
        modules = set()
        for node in ast.walk(ast.parse((ROOT / "utilities/session-shell/entry.py").read_text())):
            if isinstance(node, ast.Import):
                modules.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".")[0])
        self.assertEqual(sorted(modules - set(sys.stdlib_module_names)), ["pty_owner", "session_shell"])
        # and a release that holds only the files it had before starts and reaches the native
        with tempfile.TemporaryDirectory(prefix="emph-release-") as td:
            release = Path(td)
            for relative in ("utilities/session-shell/entry.py", "utilities/session_shell.py"):
                (release / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / relative, release / relative)
            native = release / "native.sh"
            native.write_text("#!/bin/sh\necho \"ARGS=$* DIRS=$CLAUDE_CODE_PLUGIN_DIRS\"\n")
            native.chmod(0o755)
            for args in (["--version"], ["-p", "x"]):
                result = subprocess.run([sys.executable, str(release / "utilities/session-shell/entry.py"), "claude", str(native), *args], stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=30, env={**os.environ, "CLAUDE_CODE_PLUGIN_DIRS": self.USER})
                self.assertEqual((result.returncode, result.stdout.strip()), (0, f"ARGS={' '.join(args)} DIRS={self.USER}"))

    def test_a_second_window_never_removes_the_copy_another_window_finished(self):
        # A is preparing the copy and stops; B finishes it and Claude writes its own files into it; A goes on.
        real = Path.write_bytes
        state = {"calls": 0, "b": None, "inode": None}
        def a_pauses(path, data):
            state["calls"] += 1
            if state["calls"] == 2 and state["b"] is None:
                state["b"] = Path(entry.window_mod())  # B, in the same cache, runs to the end
                (state["b"] / "tsconfig.json").write_text("{}")
                (state["b"] / ".claude-plugin/types").mkdir()
                (state["b"] / ".claude-plugin/types/index.d.ts").write_text("//")
                state["inode"] = state["b"].stat().st_ino
            return real(path, data)
        with mock.patch.object(Path, "write_bytes", a_pauses):
            a = Path(entry.window_mod())
        b = state["b"]
        self.assertEqual(a, b, "A uses the finished copy")
        self.assertEqual(b.stat().st_ino, state["inode"], "B's folder was neither removed nor replaced")
        for name in entry.MOD_FILES:
            self.assertEqual((b / name).read_bytes(), (MOD / name).read_bytes(), name)
        self.assertTrue((b / "tsconfig.json").is_file() and (b / ".claude-plugin/types/index.d.ts").is_file())
        self.assertEqual(sorted(p.name for p in b.parent.iterdir()), [b.name], "A took back its own .stage-*")

    def test_a_failed_copy_leaves_nothing(self):
        writes = []
        real = Path.write_bytes
        def failing(path, data):
            writes.append(path)
            if len(writes) == 3:
                raise OSError(28, "No space left on device")
            return real(path, data)
        with mock.patch.object(Path, "write_bytes", failing):
            seen = self.start_window([])
        self.assertEqual((seen["wrapped"], seen["returned"]), (["/usr/bin/claude"], 0))
        self.assertEqual(sorted(p.name for p in (Path(self.cache.name) / "hearting/session-shell/mods").iterdir()), [])

    def test_nothing_but_the_windows_native_carries_the_mod(self):
        mod = self.folder()
        for env_extra, args in (({}, ["-p", "x"]), ({}, ["--print", "x"]), ({}, ["--output-format", "json"]), ({"HEARTING_SHELL_SOCKET": "/x"}, []),
                                ({"HEARTING_SHELL_SOCKET": "/x"}, ["--continue"]), ({}, ["plugin", "list"])):
            # a start from inside the window (what its Claude, a worker or a person typed), with the user's own value
            for child_env in ({"CLAUDE_CODE_PLUGIN_DIRS": self.USER}, {"CLAUDE_CODE_PLUGIN_DIRS": f"{self.USER}:/b", "XDG_CACHE_HOME": "/tmp/other-cache"},
                              {"CLAUDE_CODE_PLUGIN_DIRS": self.USER, "XDG_CACHE_HOME": f"{self.cache.name}/."}):
                got = {}
                def run(exe, command, env):
                    got.update(exe=exe, command=list(command), env=dict(env))
                    raise SystemExit(0)
                with mock.patch.dict(entry.os.environ, {**child_env, **env_extra}), mock.patch.object(entry.os, "execvpe", run):
                    with self.assertRaises(SystemExit):
                        entry.main(["claude", "/usr/bin/claude", *args])
                self.assertEqual((got["exe"], got["command"]), ("/usr/bin/claude", ["/usr/bin/claude", *args]), (args, "no argument"))
                self.assertEqual(got["env"]["CLAUDE_CODE_PLUGIN_DIRS"], child_env["CLAUDE_CODE_PLUGIN_DIRS"], "the user's value exactly as given")
        # a registered worker started from a window gets the caller's environment as it was
        window = {"CLAUDE_CODE_PLUGIN_DIRS": self.USER, "XDG_CACHE_HOME": self.cache.name, "HEARTING_SHELL_SOCKET": "/s", "KEEP": "1"}
        self.assertEqual(environment_inheritance.inherited_environment(window), {"CLAUDE_CODE_PLUGIN_DIRS": self.USER, "XDG_CACHE_HOME": self.cache.name, "KEEP": "1"})
        # the mod's folder is named nowhere in the environment code
        for relative in ("utilities/environment_inheritance.py", "utilities/session-shell/pty_owner.py", "utilities/session-shell/entry.py"):
            source = (ROOT / relative).read_text()
            self.assertNotIn("without_window_mod", source, relative)
            self.assertNotIn("CLAUDE_CODE_PLUGIN_DIRS", source.replace("loads the red-emphasis mod by an argument", ""), relative)
        self.assertNotIn("emphasis", (ROOT / "utilities/environment_inheritance.py").read_text())
        self.assertTrue(mod.is_dir())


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
