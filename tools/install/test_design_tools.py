#!/usr/bin/env python3
"""The design tools of an installed release: prepared once, or one line that says what is missing.

Node, npm and the browser are stand-ins that log what they were asked to do; no test
downloads anything. The last class runs the shipped files with the host's own Node.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import design_tools_install as design  # noqa: E402
import distribution  # noqa: E402
import fixture_env  # noqa: E402
import installer  # noqa: E402

SOURCE = Path(__file__).resolve().parents[2]
OFF = "design 도구(화면 미리보기 · 화면 찍기) 꺼짐 — "
# $FAKE names the step that goes wrong; every step that ran is a line of $FAKE_LOG.
FAKE_NODE = """#!/bin/sh
case "$*" in
--version) echo v24.19.0; exit 0 ;;
"-p process.execPath") echo "$0"; exit 0 ;;
*Promise.all*) echo load >> "$FAKE_LOG"; exit 0 ;;
*cli.js*install*)
  echo "browser gc=$PLAYWRIGHT_SKIP_BROWSER_GC path=$PLAYWRIGHT_BROWSERS_PATH" >> "$FAKE_LOG"
  [ "$FAKE" != browser ] || { echo "Error: getaddrinfo ENOTFOUND cdn.playwright.dev"; exit 1; } ;;
*launchServer*)
  echo show >> "$FAKE_LOG"
  [ "$FAKE" != libraries ] || {
    echo "ProtocolError: Protocol error (Browser.getVersion): session closed. Failed to launch browser."
    echo "[pid=7][err] /b/shell: error while loading shared libraries: libnss3.so: cannot open shared object file"
    exit 1; }
  echo shell > "$FAKE_BROWSER"; echo "$FAKE_BROWSER" ;;
esac
"""
FAKE_NPM = """#!/bin/sh
echo npm >> "$FAKE_LOG"
[ "$FAKE" != packages ] || { echo "npm error code ENOTFOUND"; echo "npm error network"; exit 1; }
[ "$FAKE" != slow ] || { sleep 300 & echo $! > "$FAKE_LOG.child"; wait; }
mkdir -p node_modules/playwright
"""


class PreparationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="design-tools-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name in ("sh", "bash", "env", "git", "python3", "uname", "dirname", "readlink", "mkdir", "sleep"):
            (self.tools / name).symlink_to(shutil.which(name))
        self.write("node", FAKE_NODE)
        self.write("npm", FAKE_NPM)
        self.write("ldd", "#!/bin/sh\necho 'libnss3.so => not found'; echo 'libgbm.so.1 => not found'; echo 'libc.so.6 => /lib/libc.so.6'\n")
        env = fixture_env.build_environment(self.root, SOURCE, base={"PATH": str(self.tools)})
        env.pop("HARNESS_NO_NODE_INSTALL")
        env.update(SHELL="/bin/bash", FLEET_NOW_LANG="ko", OPENCODE_RUNTIME_VERSION="1.19.0", FAKE="",
                   FAKE_LOG=str(self.root / "log"), FAKE_BROWSER=str(self.root / "headless-shell"),
                   HARNESS_BIN_DIR=str(self.root / "home" / ".local" / "bin"))
        fixture_env.prepare_environment(env)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.releases = distribution.data_root() / "releases"
        self.use(self.release("v1.0.0"))

    def write(self, name, text):
        (self.tools / name).write_text(text)
        (self.tools / name).chmod(0o755)

    def release(self, version, lock="{}"):
        root = self.releases / version
        source = root / "tools" / "design-mcp"
        source.mkdir(parents=True)
        (source / "package.json").write_text("{}")
        (source / "package-lock.json").write_text(lock)
        (root / ".hearting-release.json").write_text("{}")
        return root

    def use(self, root):
        patcher = mock.patch.object(design, "ROOT", root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def steps(self):
        log = self.root / "log"
        return [line.split()[0] for line in log.read_text().splitlines()] if log.exists() else []

    def left(self, fake="", **kw):
        with mock.patch.dict(os.environ, FAKE=fake):
            gap = design.ensure(**kw)
        self.assertEqual((design.gap() or gap) and design.line(design.gap()), gap and design.line(gap))
        return gap and gap.reason

    @property
    def link(self):
        return distribution.data_root() / "node_modules"

    def test_a_new_release_with_the_same_lock_file_downloads_and_starts_nothing(self):
        self.assertIsNone(self.left())
        self.assertEqual(self.steps(), ["npm", "load", "browser", "show"])
        self.assertTrue((self.link / "playwright").is_dir())
        before = sorted(p.name for p in design.ROOT.rglob("*"))
        self.use(self.release("v1.0.1"))
        self.assertIsNone(design.gap())
        self.assertIsNone(self.left())
        self.assertEqual(len(self.steps()), 4)
        self.assertEqual(sorted(p.name for p in design.ROOT.rglob("*")), before)  # nothing inside a release

    def test_the_browser_cache_is_never_swept_nor_named(self):
        for system in ("Linux", "Darwin"):  # each has its own browser folder; the browser installer knows it
            with self.subTest(system), mock.patch.object(design.platform, "system", return_value=system):
                self.assertIsNone(self.left())
                self.assertEqual((self.root / "log").read_text().splitlines()[-2], "browser gc=1 path=")

    def test_each_missing_part_is_named_and_what_is_done_stays_done(self):
        for fake, words in (("packages", "패키지를 받지 못했습니다 (npm error code ENOTFOUND)"),
                            ("browser", "headless 브라우저를 받지 못했습니다 (Error: getaddrinfo ENOTFOUND"),
                            ("libraries", "빠진 시스템 라이브러리 (libnss3.so, libgbm.so.1)")):
            with self.subTest(fake):
                self.left(fake)
                self.assertTrue(design.line(design.gap()).startswith(OFF), design.line(design.gap()))
                self.assertIn(words, design.line(design.gap()))
                self.assertIn("hearting update", design.line(design.gap()))
        self.assertIsNone(self.left())
        self.assertEqual(self.steps().count("npm"), 2)  # the failed one and the one that worked

    def test_without_npm_or_node_the_line_names_it(self):
        (self.tools / "npm").rename(self.root / "npm-away")
        self.assertEqual(self.left(), "npm")
        self.write("node", "#!/bin/sh\necho v10.19.0\n")
        self.assertEqual(self.left(), "node")
        (self.tools / "node").rename(self.root / "node-away")
        self.assertEqual(self.left(), "node")
        self.assertIn("Node가 없습니다", design.line(design.gap()))
        self.assertEqual(self.steps(), [])

    def test_a_step_past_the_deadline_ends_with_its_children_and_the_next_run_goes_on(self):
        started = time.monotonic()
        self.assertEqual(self.left("slow", deadline=started + 1), "unfinished")
        self.assertLess(time.monotonic() - started, 20)
        child = int((self.root / "log.child").read_text())
        for _ in range(50):
            try:
                os.kill(child, 0)  # signal 0 only asks whether this test's own child is there
                state = Path(f"/proc/{child}/stat")
                if state.exists() and state.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("the download outlived its deadline")
        self.assertEqual([p.name for p in design._assets().parent.iterdir()], ["gap.json"])
        self.assertEqual(self.left(deadline=time.monotonic() - 1), "unfinished")
        self.assertIsNone(self.left())

    def test_a_shell_and_a_timer_with_other_browser_folders_do_not_download_twice(self):
        self.assertIsNone(self.left())
        with mock.patch.dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=str(self.root / "elsewhere")):
            self.assertIsNone(self.left())
        self.assertEqual(len(self.steps()), 4)

    def test_a_set_that_does_not_work_never_replaces_one_that_does(self):
        self.assertIsNone(self.left())
        working = os.readlink(self.link)
        self.use(self.release("v2.0.0", lock='{"new": 1}'))
        self.assertEqual(self.left("libraries"), "browser_libraries")
        self.assertEqual(os.readlink(self.link), working)
        self.assertIsNone(self.left())
        self.assertNotEqual(os.readlink(self.link), working)
        self.assertTrue(Path(working).is_dir())  # a session that started on it keeps it

    def test_a_browser_that_is_gone_is_fetched_again(self):
        self.assertIsNone(self.left())
        # destructive-ok: reason=reproduce a cleared browser cache; boundary=one file this test's stand-in wrote under its temporary folder
        (self.root / "headless-shell").unlink()
        self.assertEqual(design.gap().reason, "unfinished")
        self.assertIsNone(self.left())
        self.assertEqual(self.steps(), ["npm", "load", "browser", "show", "browser", "show"])

    def test_a_folder_that_is_not_ours_is_left_alone(self):
        (self.link / "theirs").mkdir(parents=True)
        self.assertEqual(self.left(), "packages")
        self.assertEqual([p.name for p in self.link.iterdir()], ["theirs"])

    def test_an_error_of_the_browser_is_read_for_its_cause(self):
        box = ("║ Host system is missing dependencies to run browsers. ║\n║     sudo apt-get install libnspr4\\   ║\n"
               "║         libnss3    ║\n║       ║\n║ <3 Playwright Team, libother ║")
        loader = "[err] /b/shell: error while loading shared libraries: libnss3.so: cannot open shared object file"
        for text, reason, detail in (
                (box, "browser_libraries", "libnspr4, libnss3"),
                ("Host system ...\n║ Missing libraries: ║\n║     libX.so.1 ║\n╚═╝", "browser_libraries", "libX.so.1"),
                ("Executable doesn't exist at /b/shell\n║ npx playwright install ║", "browser_download", ""),
                ("Cannot find package 'zod' imported from /r/server.js", "unfinished", ""),
                ("ProtocolError: Protocol error\n[pid=7][err] Failed to move to new namespace: denied\n   at x:1",
                 "browser_start", "Failed to move to new namespace: denied")):
            with self.subTest(reason, detail=detail):
                found = design._failure(text)
                self.assertEqual((found.reason, found.detail), (reason, detail))
        # destructive-ok: reason=reproduce a host without ldd (macOS); boundary=one stand-in this test wrote under its temporary folder
        (self.tools / "ldd").unlink()
        self.assertEqual(design._failure(loader).detail, "libnss3.so")

    def test_a_checkout_and_the_opt_out_prepare_nothing(self):
        with mock.patch.dict(os.environ, HARNESS_NO_NODE_INSTALL="1"):
            self.assertIsNone(self.left())
        self.use(SOURCE.parent / "a-checkout")
        self.assertIsNone(self.left())
        self.assertEqual(self.steps(), [])
        self.assertFalse(os.path.lexists(self.link))

    def run_command(self, *argv):
        args = installer.build_parser().parse_args(list(argv))
        return installer.COMMANDS[args.command](args)

    def test_an_activation_finishes_and_every_surface_shows_the_line(self):
        started, asked, ensure = time.monotonic(), [], design.ensure
        with mock.patch.dict(os.environ, FAKE="browser"), \
                mock.patch.object(design, "ensure", side_effect=lambda **kw: asked.append(kw) or ensure(**kw)):
            result = self.run_command("runtime", "activate", "--runtime", "codex", "--mode", "linked",
                                      "--source", str(SOURCE))
        self.assertEqual(result["exit"], installer.EXIT_OK, result["lines"])
        # The updater ends an activation at 300 seconds, so the preparation ends before that.
        self.assertLess(asked[0]["deadline"] - started, 300)
        _preserved, updater = distribution._activation_report_lines(result)
        verify = self.run_command("verify", "--runtime", "codex")
        for shown in (result["lines"], updater, verify["lines"]):
            self.assertEqual(sum("headless 브라우저를 받지 못했습니다" in line for line in shown), 1, shown)
        self.assertEqual([(row["ok"], row["warning"]) for row in verify["checks"] if row["id"] == "design-tools"],
                         [(True, True)])
        self.assertTrue(any(line.startswith("⚠ design-tools ") for line in verify["lines"]))

    def test_no_failure_leaves_the_step_that_asked(self):
        for fault, words in ((ValueError("odd"), "design tools: not prepared (odd)"),
                             (OSError(28, "No space left on device"), "No space left on device")):
            lines = []
            with mock.patch.object(design, "ensure", side_effect=fault):
                self.assertIn(words, installer._ensure_design_tools(lines))
            self.assertEqual(len(lines), 1)

    def test_an_update_that_is_already_current_goes_on_with_it(self):
        answer = {"status": "up-to-date", "version": "v1.0.0", "runtimes": [], "release_root": str(design.ROOT)}
        with mock.patch.object(distribution, "is_managed", return_value=True), \
                mock.patch.object(distribution, "update", return_value=answer):
            with mock.patch.dict(os.environ, FAKE="browser"):
                first = self.run_command("update")
            self.assertEqual(first["exit"], installer.EXIT_OK)
            self.assertEqual(sum(OFF in line for line in first["lines"]), 1)
            self.assertFalse(any(OFF in line for line in self.run_command("update")["lines"]))
            self.assertIsNone(design.gap())
            # An update that ends on another release leaves this older program's packages alone.
            answer["release_root"] = str(self.release("v3.0.0"))
            with mock.patch.object(design, "ensure", side_effect=AssertionError("not its release")):
                self.run_command("update")


@unittest.skipUnless(shutil.which("node"), "needs the host's Node")
class ShippedFilesTest(unittest.TestCase):
    """The files as a release carries them, at the depth an install gives them."""

    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="design-shipped-")
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        cls.release = cls.root / "data" / "hearting" / "releases" / "v1.0.0"
        skip = shutil.ignore_patterns("node_modules", "__pycache__", "*.test.*", "test_*", "fixtures")
        for name in ("tools/design-mcp", "tools/i18n", "tools/install", "hooks", "utilities",
                     "adapters/codex/tools/design", "adapters/opencode/tools/design"):
            shutil.copytree(SOURCE / name, cls.release / name, ignore=skip)
        (cls.release / "tools/fleet").mkdir()
        shutil.copyfile(SOURCE / "tools/fleet/config.py", cls.release / "tools/fleet/config.py")
        (cls.release / ".hearting-release.json").write_text("{}")
        cls.page = cls.root / "designs" / "preview.html"
        cls.page.parent.mkdir()
        cls.page.write_text("<h1>page</h1>")
        cls.bare = cls.root / "bare"  # a PATH with no node
        cls.bare.mkdir()
        for name in ("sh", "bash", "env", "cat", "dirname", "python3", "git"):
            (cls.bare / name).symlink_to(shutil.which(name))

    def run_tool(self, *argv, text="", path=None, **env):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        env = {"PATH": path or os.environ["PATH"], "HOME": str(home), "XDG_DATA_HOME": str(self.root / "data"),
               "XDG_CACHE_HOME": str(self.root / "cache"), "XDG_CONFIG_HOME": str(self.root / "config"),
               "AGENT_HOME": str(self.release), "FLEET_NOW_LANG": "ko", "PYTHONDONTWRITEBYTECODE": "1", **env}
        return subprocess.run([str(part) for part in argv], input=text, env=env, cwd=self.root,
                              capture_output=True, text=True, timeout=60)

    def test_an_unprepared_tool_says_one_line(self):
        server = self.run_tool("node", self.release / "tools/design-mcp/server.js")
        self.assertEqual(server.returncode, 69)
        self.assertEqual(server.stderr, "[design-mcp] " + OFF
                         + "준비가 아직 끝나지 않았습니다. 다음 `hearting update`가 이어서 합니다.\n")
        for adapter in ("codex", "opencode"):
            shot = self.run_tool("sh", self.release / f"adapters/{adapter}/tools/design/visual-harness.sh", self.page)
            self.assertEqual((shot.returncode, shot.stderr), (69, ""))
            self.assertIn("status=tool-contract\nreason=playwright-unavailable\n", shot.stdout)
            self.assertIn("detail=" + OFF, shot.stdout)
        pdf = self.run_tool("sh", self.release / "adapters/codex/tools/design/convert-harness.sh", "pdf", self.page)
        self.assertEqual((pdf.returncode, pdf.stderr.count("\n")), (1, 1))
        self.assertTrue(pdf.stderr.startswith(OFF), pdf.stderr)

    def test_the_hook_says_one_line_and_never_stops_the_edit(self):
        payload = json.dumps({"tool_input": {"file_path": str(self.page)}})
        hook = self.release / "hooks/design-postwrite.sh"
        for path, words in ((None, "준비가 아직"), (str(self.bare), "Node가 없습니다")):
            said = self.run_tool("bash", hook, text=payload, path=path)
            self.assertEqual((said.returncode, said.stdout, said.stderr.count("\n")), (0, "", 1), said.stderr)
            self.assertTrue(said.stderr.startswith(OFF + words), said.stderr)

    def test_a_wrapper_without_node_says_so_in_both_forms(self):
        for script, argv in (("codex/tools/design/visual-harness.sh", [self.page]),
                             ("codex/tools/design/convert-harness.sh", ["bundle", self.page]),
                             ("opencode/tools/design/visual-harness.sh", [self.page])):
            said = self.run_tool("sh", self.release / "adapters" / script, *argv, path=str(self.bare))
            self.assertEqual((said.returncode, said.stderr.count("\n")), (69, 1), said.stderr)
            self.assertTrue(said.stdout.endswith("status=tool-contract\nreason=node-unavailable\n"), said.stdout)
            self.assertIn("Node가 없습니다", said.stderr)

    def test_a_wrapper_passes_over_a_python_that_is_too_old(self):
        old = self.root / "old"
        old.mkdir()
        (old / "python3").write_text("#!/bin/sh\necho 'SyntaxError: invalid syntax' >&2\nexit 1\n")
        (old / "python3").chmod(0o755)
        for script, argv, code in (("codex/tools/design/visual-harness.sh", [self.page], 69),
                                   ("codex/tools/design/convert-harness.sh", ["pdf", self.page], 1),
                                   ("opencode/tools/design/visual-harness.sh", [self.page], 69)):
            said = self.run_tool("sh", self.release / "adapters" / script, *argv, path=f"{old}:{os.environ['PATH']}")
            self.assertEqual(said.returncode, code, said.stderr)
            self.assertNotIn("node-unavailable", said.stdout)
            self.assertIn(OFF + "준비가 아직", said.stdout + said.stderr)

    def test_the_tools_start_the_browser_the_installer_saw_working(self):
        assets, browser = self.root / "assets", self.root / "recorded-browser"
        package = assets / "node_modules" / "playwright"
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"type": "module", "main": "index.js"}')
        (package / "index.js").write_text("export const chromium = { launch: async (o) => String(o.executablePath) };")
        (assets / "ready.json").write_text(json.dumps({"key": "k", "browser": str(browser)}))
        checkout = self.root / "a-checkout"
        shutil.copytree(self.release / "tools", checkout / "tools")
        shutil.copytree(assets / "node_modules", checkout / "tools/design-mcp/node_modules")
        link = self.release.parent.parent / "node_modules"
        link.symlink_to(assets / "node_modules")
        # destructive-ok: reason=leave the fixture release unprepared for the other cases; boundary=one symlink this test made
        self.addCleanup(link.unlink)

        def started(root):
            code = f"import('{root}/tools/design-mcp/browser.mjs').then(async (m) => console.log(await m.launch()))"
            return self.run_tool("node", "-e", code, PLAYWRIGHT_BROWSERS_PATH=str(self.root / "elsewhere")).stdout.strip()

        self.assertEqual(started(self.release), "undefined")  # a recorded file that is gone
        browser.write_text("")
        self.assertEqual(started(self.release), str(browser))
        self.assertEqual(started(checkout), "undefined")

    def test_a_checkout_is_told_to_install_its_own(self):
        copy = self.root / "checkout"
        shutil.copytree(self.release, copy, ignore=shutil.ignore_patterns(".hearting-release.json"))
        said = self.run_tool("node", copy / "tools/design-mcp/server.js")
        self.assertIn(f"({copy / 'tools/design-mcp'})", said.stderr)
        self.assertIn("npm ci", said.stderr)

    def test_every_release_finds_the_packages_through_the_one_link(self):
        packages = self.root / "packages"
        for name, body in (("@modelcontextprotocol/sdk/server/mcp.js", "export class McpServer { tool() {} async connect() {} }"),
                           ("@modelcontextprotocol/sdk/server/stdio.js", "export class StdioServerTransport {}"),
                           ("zod/index.js", "const any = new Proxy(() => any, { get: () => any }); export const z = any;"),
                           ("sharp/index.js", "export default 1;")):
            file = packages / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body)
        for name in ("@modelcontextprotocol/sdk", "zod", "sharp"):
            (packages / name / "package.json").write_text('{"type": "module", "main": "index.js"}')
        link = self.release.parent.parent / "node_modules"
        link.symlink_to(packages)
        # destructive-ok: reason=leave the fixture release unprepared for the other cases; boundary=one symlink this test made
        self.addCleanup(link.unlink)
        registered = self.root / "claude-tools"  # ~/.claude/tools is a link, and so is the file in it
        registered.symlink_to(self.release / "tools")
        for server in (self.release / "tools", registered):
            said = self.run_tool("node", server / "design-mcp/server.js")
            self.assertEqual((said.returncode, said.stderr), (0, f"[design-mcp] ready (root={self.root})\n"))


if __name__ == "__main__":
    unittest.main()
