#!/usr/bin/env python3
"""A host without Node: the release path brings Node before the panel, or says why it is off.

The release installer and `update` both reach `runtime activate`; these run that
command against a private HOME whose PATH has no node. Only the download is fake.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import hashlib
import http.server
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "i18n"))  # a case picked alone imports ui_text
import distribution  # noqa: E402
import fixture_env  # noqa: E402
import installer  # noqa: E402
import node_runtime  # noqa: E402
import session_shell_install  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
VERSION = "v24.19.0"
TOP = f"node-{VERSION}-linux-x64"
# A stand-in node: versions, its own path, the ABI probe, the require check and `npm ci` (run through it).
FAKE_NODE = (b"#!/bin/sh\ncase \"$1\" in\n--version) echo v24.19.0 ;;\n"
             b"-p) if [ \"$2\" = process.execPath ]; then echo \"$0\"; else echo 137; fi ;;\n"
             b"esac\nexit 0\n")
FAKE_NPM = b"#!/usr/bin/env node\n"
KOREAN_OFF = "session shell: 패널 꺼짐 — Node가 없습니다."
# A release from before the panel looked for Node beyond PATH: assets only.
OLD_ENTRY = """import hashlib, os, subprocess
from pathlib import Path
def asset_key(node):
    lock = (Path(__file__).parent / "package-lock.json").read_bytes()
    abi = subprocess.check_output([node, "-p", "process.versions.modules"], timeout=5).strip()
    return hashlib.sha256(lock + b"\\0" + abi).hexdigest()[:24]
def asset_root(node):
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return cache / "hearting" / "session-shell" / asset_key(node)
"""


def _archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as archive:
        for name, payload in (("node", FAKE_NODE), ("npm", FAKE_NPM)):
            info = tarfile.TarInfo(f"{TOP}/bin/{name}")
            info.size, info.mode = len(payload), 0o755
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


class NodelessHostTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="panel-node-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        tools = self.root / "tools"
        tools.mkdir()
        for name in ("sh", "bash", "env", "tar", "xz", "git", "python3", "uname", "dirname", "readlink"):
            (tools / name).symlink_to(shutil.which(name))
        for harness in ("claude", "codex"):
            (tools / harness).write_text("#!/bin/sh\necho native\n")
            (tools / harness).chmod(0o755)
        env = fixture_env.build_environment(self.root, ROOT, base={"PATH": str(tools)})
        env.pop("HARNESS_NO_NODE_INSTALL")
        env.update(SHELL="/bin/bash", FLEET_NOW_LANG="ko", OPENCODE_RUNTIME_VERSION="1.19.0",
                   HARNESS_BIN_DIR=str(self.root / "home" / ".local" / "bin"))
        fixture_env.prepare_environment(env)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertIsNone(shutil.which("node"))
        self.fetched = []

    @contextlib.contextmanager
    def network(self, reachable=True):
        archive = _archive()

        def fetch(url, limit):
            self.fetched.append(url)
            if not reachable:
                raise urllib.error.URLError("no route to host")
            if url.endswith("index.json"):
                return json.dumps([{"version": VERSION, "lts": "Jod"}]).encode()
            return f"{hashlib.sha256(archive).hexdigest()}  {TOP}.tar.xz\n".encode()

        def download(url, destination, expected, deadline=None):
            destination.write_bytes(archive)

        with mock.patch.object(node_runtime, "_fetch_bytes", side_effect=fetch), \
                mock.patch.object(node_runtime, "_download_verified", side_effect=download), \
                mock.patch.object(node_runtime.platform, "system", return_value="Linux"), \
                mock.patch.object(node_runtime.platform, "machine", return_value="x86_64"):
            yield

    def run_command(self, *argv):
        args = installer.build_parser().parse_args(list(argv))
        return installer.COMMANDS[args.command](args)

    def activate(self):
        result = self.run_command("runtime", "activate", "--runtime", "codex",
                                  "--mode", "linked", "--source", str(ROOT))
        self.assertEqual(result["exit"], installer.EXIT_OK, result["lines"])
        return result

    def wrapper(self):
        return session_shell_install._bin() / "codex"

    def status_line(self):
        return self.run_command("session", "shell", "status")["lines"]

    def panel_check(self):
        return [row for row in self.run_command("verify", "--runtime", "codex")["checks"]
                if row["id"] == "session-shell.panel"]

    def build_with(self, compilers, *, npm="exit 0", **environment):
        """Prepare the panel with these stand-in compilers (name to exit code): the CXX npm was given."""
        case = Path(tempfile.mkdtemp(dir=self.root))  # its own programs and cache, so each one builds
        programs = {"node": FAKE_NODE.decode(), "npm": f'#!/bin/sh\necho "${{CXX-none}}" > {case}/cxx\n{npm}\n',
                    **{name: f"#!/bin/sh\nexit {code}\n" for name, code in compilers.items()}}
        for name, text in programs.items():
            (case / name).write_text(text)
            (case / name).chmod(0o755)
        with mock.patch.object(session_shell_install.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"PATH": f"{case}:{os.environ['PATH']}",
                                             "XDG_CACHE_HOME": str(case / "cache"), **environment}):
            session_shell_install.prepare_assets()
        return Path((case / "cxx").read_text().strip()).name

    def test_a_host_whose_compiler_is_too_old_builds_with_the_newer_one_beside_it(self):
        self.assertEqual(self.build_with({"g++": 1, "g++-9": 1, "g++-10": 0, "g++-12": 0}), "g++-12")
        self.assertEqual(self.build_with({"g++": 1, "g++-10": 0, "g++-12": 1}), "g++-10")
        # A compiler that can build it, and one the person chose, stay as they are.
        self.assertEqual(self.build_with({"g++": 0, "g++-12": 0}), "none")
        self.assertEqual(self.build_with({"g++": 1, "g++-12": 0}, CXX="mine"), "mine")

    def test_a_build_no_compiler_here_can_do_says_what_is_missing(self):
        refused = "echo \"npm error g++: error: unrecognized command line option '-std=gnu++20'\"; exit 1"
        with self.assertRaisesRegex(ValueError, "native launchers remain in use; the C.. compiler is too old"):
            self.build_with({"g++": 1}, npm=refused)
        with self.assertRaisesRegex(ValueError, "native launchers remain in use$"):
            self.build_with({"g++": 1}, npm="echo npm error network; exit 1")

    def test_first_install_and_update_bring_node_before_the_panel(self):
        order = []
        ensure_node, ensure_panel = node_runtime.ensure_node, session_shell_install.ensure
        with self.network(), \
                mock.patch.object(node_runtime, "ensure_node",
                                  side_effect=lambda **kw: order.append("node") or ensure_node(**kw)), \
                mock.patch.object(session_shell_install, "ensure",
                                  side_effect=lambda **kw: order.append("panel") or ensure_panel(**kw)):
            first = self.activate()
            self.assertEqual(order, ["node", "panel"])
            self.assertTrue(self.wrapper().is_file(), first["lines"])
            self.assertTrue(any("-> installed" in line for line in first["notices"]))
            self.assertEqual(self.status_line(), ["session shell: enabled"])
            self.assertEqual(self.panel_check(), [])
            downloads = len(self.fetched)
            # An update activates again, still without node on PATH: the installed copy serves.
            second = self.activate()
        self.assertEqual(order[-2:], ["node", "panel"])
        self.assertEqual(len(self.fetched), downloads)
        self.assertIn("reusing managed node", " ".join(second["lines"]))
        self.assertFalse(any("session shell: " in line for line in second.get("notices", [])))

    def test_status_names_the_agents_this_terminal_still_opens_without_the_panel(self):
        with self.network():
            self.activate()
        enabled = ["session shell: enabled"]
        with mock.patch.object(sys, "stdout", io.StringIO()) as terminal:
            terminal.isatty = lambda: True
            # Opened before the panel was turned on: its PATH finds the native CLIs.
            old = self.run_command("session", "shell", "status")
            again = self.run_command("session", "shell", "enable")
            with mock.patch.dict(os.environ, {"PATH": f"{session_shell_install._bin()}{os.pathsep}{os.environ['PATH']}"}):
                new = self.status_line()
            self.run_command("session", "shell", "disable")
            off = self.status_line()
        self.assertEqual(old["session_shell"]["native_here"], ["claude", "codex"])
        self.assertEqual((old["lines"][:1], len(old["lines"])), (enabled, 2))
        self.assertTrue(old["lines"][1].startswith("이 터미널에서는 claude, codex가 아직 패널 없이"), old["lines"])
        self.assertEqual(again["lines"], old["lines"])
        self.assertEqual((new, off), (enabled, ["session shell: disabled"]))

    def test_a_skipped_login_file_is_visible_in_release_install_notices(self):
        login = Path(os.environ["HOME"]) / ".profile"
        shared = self.root / "dotfiles-profile"
        shared.write_bytes(b"# user-managed profile\n")
        login.symlink_to(shared)

        with self.network():
            result = self.activate()
        warning = f"Bash 로그인 파일 {str(login)!r} 건너뜀 (심볼릭 링크)."
        self.assertIn(warning, result["lines"])
        self.assertIn(warning, result["notices"])
        _, release_lines = distribution._activation_report_lines(result)
        self.assertIn(f"codex: {warning}", release_lines)
        self.assertEqual(login.readlink(), shared)
        self.assertTrue(self.wrapper().is_file())

    def test_without_node_every_surface_says_the_panel_is_off_and_the_install_finishes(self):
        with self.network(reachable=False):
            result = self.activate()
        self.assertFalse(self.wrapper().exists())
        self.assertTrue(result["lines"][-1].startswith(KOREAN_OFF), "\n".join(result["lines"]))
        self.assertIn("hearting session shell enable", result["lines"][-1])
        # The updater and the release installer print only what the activation report notices.
        _preserved, report_lines = distribution._activation_report_lines(result)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            distribution._print_result({"status": "installed", "report_lines": report_lines,
                                        "path_hint": "/x", "auto_update": {"status": "disabled", "kind": "-"}},
                                       False)
        self.assertIn("패널 꺼짐 — Node가 없습니다.", output.getvalue().splitlines()[-1])
        self.assertTrue(self.status_line()[0].startswith(KOREAN_OFF), self.status_line())
        self.assertEqual([row["ok"] for row in self.panel_check()], [False])
        # Node arrives later: the next activation prepares the panel by itself.
        with self.network():
            self.activate()
        self.assertTrue(self.wrapper().is_file())
        self.assertEqual(self.status_line(), ["session shell: enabled"])

    def user_node(self, directory):
        """A person's own Node, which only their interactive shell puts on PATH."""
        folder = self.root / directory
        folder.mkdir(parents=True, exist_ok=True)
        for name, payload in (("node", FAKE_NODE), ("npm", FAKE_NPM)):
            (folder / name).write_bytes(payload)
            (folder / name).chmod(0o755)
        return folder

    def interactive_install(self, folder):
        with self.network(), mock.patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ['PATH']}"}):
            self.activate()
        self.assertTrue(self.wrapper().is_file())
        self.assertIsNone(shutil.which("node"))  # from here on: `ssh host '<command>'`

    def assert_non_interactive_shell_sees_the_panel(self, folder):
        self.assertEqual(self.panel_check(), [])
        self.assertEqual(self.status_line(), ["session shell: enabled"])
        with self.network():
            update = self.activate()
        self.assertEqual(self.fetched, [], update["lines"])
        self.assertFalse(node_runtime._node_root().exists())
        self.assertFalse(any("패널 꺼짐" in line for line in update["lines"]), update["lines"])
        self.assertIsNone(installer._panel_off_line())  # what an up-to-date `update` ends with
        entry = session_shell_install._entry()
        self.assertEqual(entry.find_node(), str(folder / "node"))
        with mock.patch.object(subprocess, "check_output", side_effect=AssertionError("a window probes no Node")):
            self.assertEqual(entry.find_node(probe=False), str(folder / "node"))  # what a new window runs

    def test_non_interactive_verify_and_update_keep_a_node_in_the_user_bin(self):
        folder = self.user_node("home/.local/bin")
        self.interactive_install(folder)
        self.assert_non_interactive_shell_sees_the_panel(folder)

    def test_non_interactive_verify_and_update_keep_the_node_the_panel_was_built_with(self):
        folder = self.user_node("opt/node-24/bin")  # no common place: only the install knows it
        self.interactive_install(folder)
        self.assert_non_interactive_shell_sees_the_panel(folder)

    def test_an_install_made_before_the_record_is_read_from_common_user_places(self):
        for place in ("home/.local/bin", "home/.nvm/versions/node/v24.19.0/bin"):
            with self.subTest(place):
                folder = self.user_node(place)
                self.interactive_install(folder)
                # destructive-ok: reason=reproduce an install that kept no record of its Node; boundary=one file under this test's temporary HOME
                (session_shell_install._bin().parent / "node").unlink(missing_ok=True)
                self.assert_non_interactive_shell_sees_the_panel(folder)
                # destructive-ok: reason=remove this case's Node before the next one; boundary=two files this test wrote under its temporary HOME
                (folder / "node").unlink(), (folder / "npm").unlink()

    def test_every_off_line_says_how_to_turn_the_panel_off(self):
        import ui_text
        for reason in ("node", "npm", "not_ready"):
            for language in ui_text.LANGUAGES:
                with self.subTest(reason=reason, language=language):
                    self.assertIn("hearting session shell disable",
                                  ui_text.text(f"session_shell.panel_off_{reason}", language))
        with self.network(reachable=False):
            self.activate()
        self.assertEqual([row["ok"] for row in self.panel_check()], [False])
        self.run_command("session", "shell", "disable")  # the line's own way out
        self.assertEqual(self.panel_check(), [])

    def test_a_release_list_cut_off_in_transit_is_a_warning_and_the_activation_finishes(self):
        class Cut(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b'400\r\n[{"version": "v24')  # 1024 bytes announced, then the line drops
                self.close_connection = True

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Cut)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/index.json"
        with mock.patch.object(node_runtime, "DIST_INDEX_URL", url), \
                mock.patch.object(node_runtime.platform, "system", return_value="Linux"), \
                mock.patch.object(node_runtime.platform, "machine", return_value="x86_64"):
            result = self.activate()
        self.assertTrue(any("node install failed" in line for line in result["lines"]), result["lines"])
        self.assertTrue(result["lines"][-1].startswith(KOREAN_OFF), result["lines"])

    def test_checkout_install_runs_node_before_the_panel(self):
        order = []
        with mock.patch.object(node_runtime, "ensure_node",
                               side_effect=lambda **kw: order.append("node") or {
                                   "id": "host.node-runtime", "status": "warning", "detail": "unavailable"}), \
                mock.patch.object(installer, "_ensure_session_shell",
                                  side_effect=lambda *a, **kw: order.append("panel")):
            self.run_command("install", "codex", "--dry-run")
        self.assertEqual(order, ["node", "panel"])

    def test_a_panel_turned_off_by_the_user_is_not_reported(self):
        session_shell_install.set_enabled(False)
        with self.network(reachable=False):
            result = self.activate()
        self.assertFalse(any("패널" in line for line in result["lines"]))
        self.assertEqual(self.status_line(), ["session shell: disabled"])
        self.assertEqual(self.panel_check(), [])

    def test_a_download_past_the_activation_deadline_is_a_warning(self):
        with mock.patch.object(node_runtime, "_fetch_bytes",
                               return_value=json.dumps([{"version": VERSION, "lts": "Jod"}]).encode()), \
                mock.patch.object(node_runtime, "_expected_checksum", return_value="0" * 64), \
                mock.patch.object(node_runtime.platform, "system", return_value="Linux"), \
                mock.patch.object(node_runtime.platform, "machine", return_value="x86_64"):
            result = node_runtime.ensure_node(deadline=time.monotonic() - 1)
        self.assertEqual(result["status"], "warning")
        self.assertIn("ran out of time", result["detail"])

    def test_a_path_node_below_the_floor_yields_to_the_installed_copy(self):
        entry = session_shell_install._entry()
        old = self.root / "tools" / "node"
        old.write_text("#!/bin/sh\necho v12.22.9\n")
        old.chmod(0o755)
        self.assertEqual(entry.find_node(), str(old))  # nothing else to use
        with self.network():
            self.assertEqual(node_runtime.ensure_node()["status"], "installed")
        managed = node_runtime._node_root() / "current" / "bin" / "node"
        self.assertEqual(entry.find_node(), str(managed))
        old.write_text("#!/bin/sh\necho v22.1.0\n")
        self.assertEqual(entry.find_node(), str(old))
        old.write_text("#!/bin/sh\necho v12.22.9\n")
        self.assertEqual(entry.find_node(probe=False), str(managed))  # a window before any record
        with self.network():
            self.activate()  # records the copy the panel was built with
        with mock.patch.object(subprocess, "check_output", side_effect=AssertionError("a window probes no Node")):
            self.assertEqual(entry.find_node(probe=False), str(managed))  # a window takes it, unprobed
        self.assertEqual(entry.MIN_NODE, node_runtime.MIN_NODE)

    def test_a_broken_record_never_stops_a_window_and_is_rewritten(self):
        folder = self.user_node("home/.local/bin")
        self.interactive_install(folder)
        record = session_shell_install._bin().parent / "node"
        entry = session_shell_install._entry()
        for broken in (b"/\n", b"/\0\0\n", b"\0" * 40):
            with self.subTest(broken=broken):
                record.write_bytes(broken)
                self.assertEqual(entry.find_node(probe=False), str(folder / "node"))  # what a window runs
                self.assertEqual(self.panel_check(), [])
        with self.network():
            self.activate()
        self.assertEqual(self.fetched, [])
        self.assertEqual(record.read_text(), f"{folder / 'node'}\n")

    def test_a_node_without_npm_does_not_stand_in_for_one_that_can_build_the_panel(self):
        folder = self.user_node("home/.local/bin")
        # destructive-ok: reason=leave this case a node with no npm; boundary=one file this test wrote under its temporary HOME
        (folder / "npm").unlink()
        with self.network():
            result = self.activate()
        self.assertTrue(self.fetched, result["lines"])
        self.assertTrue(self.wrapper().is_file(), result["lines"])
        self.assertEqual(self.panel_check(), [])
        self.assertEqual((folder / "node").read_bytes(), FAKE_NODE)  # the person's own stays

    def test_enable_does_not_depend_on_an_older_agent_home(self):
        folder = self.user_node("opt/node-24/bin")
        older = self.root / "older"
        shell = older / "utilities" / "session-shell"
        shell.mkdir(parents=True)
        for source in (ROOT / "utilities").iterdir():
            if source.name != "session-shell":
                (older / "utilities" / source.name).symlink_to(source)
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(ROOT / "utilities" / "session-shell" / name, shell / name)
        (shell / "entry.py").write_text(OLD_ENTRY)
        env = dict(os.environ, AGENT_HOME=str(older), PATH=f"{folder}{os.pathsep}{os.environ['PATH']}")
        done = subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), "session", "shell", "enable"],
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "session shell: enabled"), done.stderr[-2000:])
        record = session_shell_install._bin().parent / "node"
        self.assertEqual(record.read_text(), f"{folder / 'node'}\n")


if __name__ == "__main__":
    unittest.main()
