#!/usr/bin/env python3
"""The design tools of an installed release: prepared once, or one line that says what is missing.

Node, npm and the browser are stand-ins that log what they were asked to do; no test
downloads anything. The last class runs the shipped files with the host's own Node.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import fcntl
import io
import json
import pty
import shutil
import signal
import subprocess
import tempfile
import termios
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
*cli.js*--dry-run*) echo "  Install location:    $FAKE_BROWSER.d" ;;
*cli.js*install*)
  mkdir -p "$TMPDIR/playwright-download-x" "$FAKE_BROWSER.d"
  [ "$FAKE" != stuck ] || { echo "$TMPDIR" > "$FAKE_LOG.tmp"; sleep 300; }
  echo "browser gc=$PLAYWRIGHT_SKIP_BROWSER_GC path=$PLAYWRIGHT_BROWSERS_PATH" >> "$FAKE_LOG"
  [ "$FAKE" != browser ] || { echo "Error: getaddrinfo ENOTFOUND cdn.playwright.dev"; exit 1; }
  : > "$FAKE_BROWSER.d/INSTALLATION_COMPLETE" ;;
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
[ "$FAKE" != slow ] || { trap '' TERM; sleep 300 & echo $! > "$FAKE_LOG.child"; wait; }
[ "$FAKE" != late ] || sleep 1
mkdir -p node_modules/playwright
: > node_modules/playwright/cli.js
"""
# An update: the outer program keeps what the activation prints and kills it a moment after a Ctrl-C.
PREPARE = """
import signal, subprocess, sys
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGHUP, signal.SIG_DFL)
if sys.argv[1] == "outer":
    said = subprocess.run([sys.executable, "-B", "-c", sys.argv[2], "inner", *sys.argv[2:]], capture_output=True, text=True)
    sys.exit(said.returncode)
from pathlib import Path
sys.path.insert(0, sys.argv[3])
import design_tools_install as design
design.ROOT = Path(sys.argv[4])
design.ensure()
"""


class PreparationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="design-tools-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name in ("sh", "bash", "env", "git", "python3", "uname", "dirname", "readlink", "mkdir", "sleep", "rm"):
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

    def said(self, fake="", **kw):
        """How many lines a preparation gives the person who waits (no terminal here, so on stderr)."""
        with contextlib.redirect_stderr(io.StringIO()) as shown:
            self.left(fake, **kw)
        self.assertEqual(shown.getvalue().count("\n"), shown.getvalue().count("에 필요한 파일을 받는 중입니다."))
        return shown.getvalue().count("\n")

    def update(self, **kw):
        """The preparation as an update runs it, in a process group of its own."""
        return subprocess.Popen([sys.executable, "-B", "-c", PREPARE, "outer", PREPARE, str(SOURCE / "tools/install"),
                                 str(design.ROOT)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True, **kw)

    def soon(self, what, message):
        for _ in range(200):
            if what():
                return
            time.sleep(0.1)
        self.fail(message)

    def child_ended(self):
        child = int((self.root / "log.child").read_text())
        try:
            os.kill(child, 0)  # signal 0 only asks whether this test's own child is there
        except ProcessLookupError:
            return True
        state = Path(f"/proc/{child}/stat")
        return state.exists() and state.read_text().rsplit(")", 1)[1].split()[0] == "Z"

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
        self.soon(self.child_ended, "the download outlived its deadline")
        self.assertEqual([p.name for p in design._assets().parent.iterdir()], ["gap.json"])
        self.assertEqual(self.left(deadline=time.monotonic() - 1), "unfinished")
        self.assertIsNone(self.left())

    def test_an_interrupted_update_leaves_no_download_and_no_folder(self):
        for sign in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM, signal.SIGKILL):
            with self.subTest(sign.name), mock.patch.dict(os.environ, FAKE="slow"):
                (self.root / "log.child").write_text("")
                with self.update() as update:
                    self.soon(lambda: (self.root / "log.child").read_text().strip(), "npm never started")
                    os.killpg(update.pid, sign)  # the group this test started: the update and its activation
                self.soon(self.child_ended, "the download outlived its update")
                self.soon(lambda: not list(design._assets().parent.iterdir()), "a half-built folder stayed")

    def test_a_browser_download_past_the_deadline_leaves_no_file(self):
        self.assertEqual(self.left("stuck", deadline=time.monotonic() + 4), "unfinished")
        folder = Path((self.root / "log.tmp").read_text().strip())
        self.assertNotEqual(folder, Path(tempfile.gettempdir()))
        self.assertFalse(folder.exists())

    def test_every_step_of_a_build_shares_one_deadline(self):
        given, wait = {}, subprocess.Popen.wait

        def recorded(step, timeout=None):
            given[" ".join(step.args)] = timeout
            return wait(step, timeout=timeout)

        with mock.patch.object(subprocess.Popen, "wait", recorded):
            self.left("late", deadline=time.monotonic() + 60)  # npm takes a second of it
        npm, load = (next(left for name, left in given.items() if part in name) for part in ("npm ci", "Promise.all"))
        self.assertLessEqual(npm, 60)
        self.assertLessEqual(load, npm - 1)

    def test_a_download_is_announced_once_and_only_when_there_is_one(self):
        self.assertEqual(self.said(deadline=time.monotonic() - 1), 0)
        self.assertEqual(self.said("libraries"), 1)
        self.assertEqual(self.said("libraries"), 0)  # the packages and the browser are here
        self.assertEqual(self.said(), 0)
        self.assertEqual(self.said(), 0)
        # destructive-ok: reason=reproduce a cleared browser cache; boundary=two files this test's stand-in wrote under its temporary folder
        (self.root / "headless-shell").unlink()
        (self.root / "headless-shell.d" / "INSTALLATION_COMPLETE").unlink()  # destructive-ok: reason=as above; boundary=as above
        self.assertEqual(self.said(), 1)

    def test_the_announcement_reaches_the_terminal_past_an_updater_that_keeps_all_output(self):
        master, terminal = pty.openpty()
        self.addCleanup(os.close, master)
        with self.update(pass_fds=(terminal,),
                         preexec_fn=lambda: fcntl.ioctl(terminal, termios.TIOCSCTTY, 0)) as update:
            os.close(terminal)
            self.assertEqual((update.communicate(timeout=60), update.returncode), (("", ""), 0))
        self.assertIn("받는 중입니다", os.read(master, 4096).decode())

    def test_two_preparations_at_once_share_what_the_first_one_published(self):
        for owner, name in ((design.shell.os, "rename"), (design.safe_fs, "atomic_write_symlink")):
            with self.subTest(name):
                self.use(self.release("v-" + name, lock=json.dumps(name)))
                step, theirs = getattr(owner, name), []

                def overtaken(*args, **kw):
                    first.stop()
                    self.assertIsNone(design.ensure())  # the other one, from start to end
                    theirs.append(design._assets().stat().st_ino)
                    return step(*args, **kw)

                first = mock.patch.object(owner, name, side_effect=overtaken)
                first.start()
                self.assertIsNone(self.left())
                self.assertEqual([design._assets().stat().st_ino], theirs)
                self.assertFalse([p for p in design._assets().parent.iterdir() if p.name.startswith(".")])

    def test_an_emptied_asset_folder_is_made_again(self):
        self.assertIsNone(self.left())
        target = design._assets()
        for gone in (["node_modules"], ["node_modules", "ready.json"], ["ready.json"],
                     ["node_modules/playwright/cli.js", "ready.json"]):
            with self.subTest(gone):
                for name in gone:
                    # destructive-ok: reason=reproduce a partly cleared cache; boundary=stand-in packages under this test's temporary folder
                    shutil.rmtree(target / name) if (target / name).is_dir() else (target / name).unlink()
                self.assertEqual(design.gap().reason, "unfinished")
                self.assertIsNone(self.left())
                self.assertIsNone(design.gap())
                self.assertEqual([p.name for p in target.parent.iterdir()], [target.name])
        panel = design.shell.prepare_assets()  # the session panel publishes through the same step
        (panel / "ready.json").unlink()  # destructive-ok: reason=as above; boundary=as above
        self.assertTrue(design.shell._ready(design.shell.prepare_assets()))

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
        with mock.patch.object(design, "ensure", side_effect=lambda **kw: asked.append(kw)):
            refresh = self.run_command("runtime", "refresh", "--runtime", "codex")
        self.assertEqual((refresh["exit"], len(asked)), (installer.EXIT_OK, 1))  # an update may refresh each runtime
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


SERVER_PACKAGES = {
    "@modelcontextprotocol/sdk/server/stdio.js": "export class StdioServerTransport {}",
    "zod/index.js": "const any = new Proxy(() => any, { get: () => any }); export const z = any;",
    "sharp/index.js": "export default 1;"}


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

    def tool_env(self, path=None, **env):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        return {"PATH": path or os.environ["PATH"], "HOME": str(home), "XDG_DATA_HOME": str(self.root / "data"),
                "XDG_CACHE_HOME": str(self.root / "cache"), "XDG_CONFIG_HOME": str(self.root / "config"),
                "AGENT_HOME": str(self.release), "FLEET_NOW_LANG": "ko", "PYTHONDONTWRITEBYTECODE": "1", **env}

    def run_tool(self, *argv, text="", path=None, **env):
        return subprocess.run([str(part) for part in argv], input=text, env=self.tool_env(path, **env), cwd=self.root,
                              capture_output=True, text=True, timeout=60)

    def share(self, packages, files):
        """Stand-in ``packages`` behind the one link every release finds its packages through."""
        for name, body in files.items():
            file = packages / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body)
        for name in {"/".join(name.split("/")[:2 if name[0] == "@" else 1]) for name in files}:
            (packages / name / "package.json").write_text('{"type": "module", "main": "index.js"}')
        link = self.release.parent.parent / "node_modules"
        link.symlink_to(packages)
        # destructive-ok: reason=leave the fixture release unprepared for the other cases; boundary=one symlink this test made
        self.addCleanup(link.unlink)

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

    def test_a_skipped_preparation_names_its_variable(self):
        said = self.run_tool("node", self.release / "tools/design-mcp/server.js", HARNESS_NO_NODE_INSTALL="1")
        self.assertEqual((said.returncode, said.stderr.count("\n")), (69, 1), said.stderr)
        self.assertIn(OFF + "HARNESS_NO_NODE_INSTALL=1이 있어", said.stderr)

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
        self.share(assets / "node_modules", {
            "playwright/index.js": "export const chromium = { launch: async (o) => String(o.executablePath) };"})
        (assets / "ready.json").write_text(json.dumps({"key": "k", "browser": str(browser)}))
        checkout = self.root / "a-checkout"
        shutil.copytree(self.release / "tools", checkout / "tools")
        shutil.copytree(assets / "node_modules", checkout / "tools/design-mcp/node_modules")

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
        self.share(self.root / "packages", {**SERVER_PACKAGES, "@modelcontextprotocol/sdk/server/mcp.js":
                                            "export class McpServer { tool() {} async connect() {} }"})
        registered = self.root / "claude-tools"  # ~/.claude/tools is a link, and so is the file in it
        registered.symlink_to(self.release / "tools")
        for server in (self.release / "tools", registered):
            said = self.run_tool("node", server / "design-mcp/server.js")
            self.assertEqual((said.returncode, said.stderr), (0, f"[design-mcp] ready (root={self.root})\n"))

    def test_a_server_whose_client_is_gone_closes_its_browser_and_ends(self):
        self.share(self.root / "serving", {
            **SERVER_PACKAGES,
            "@modelcontextprotocol/sdk/server/mcp.js": """export class McpServer {
  tool(name, _about, _fields, run) { this[name] = run; }
  async connect() {
    process.stdin.on("data", async (path) => {
      await this.preview({ path: String(path).trim() });
      console.error("previewed");
    });
  }
}""",
            "playwright/index.js": """const page = new Proxy({}, { get: (_, name) => (name === "then" ? undefined : async () => name) });
const close = async () => console.error("browser closed");
export const chromium = { launch: async () => ({ newPage: async () => page, close }) };"""})
        for how, end in (("input closed", lambda server: server.stdin.close()), ("SIGTERM", lambda server: server.terminate())):
            with self.subTest(how), subprocess.Popen(
                    ["node", str(self.release / "tools/design-mcp/server.js")], env=self.tool_env(), cwd=self.root,
                    stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as server:
                try:
                    print(self.page, file=server.stdin, flush=True)
                    self.assertIn("ready", server.stderr.readline())
                    self.assertEqual(server.stderr.readline(), "previewed\n")  # a page and the static server are up
                    end(server)
                    self.assertEqual((server.wait(timeout=10), server.stderr.read()), (0, "browser closed\n"))
                finally:
                    server.kill()


if __name__ == "__main__":
    unittest.main()
