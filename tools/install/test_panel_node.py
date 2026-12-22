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
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import distribution  # noqa: E402
import fixture_env  # noqa: E402
import installer  # noqa: E402
import node_runtime  # noqa: E402
import session_shell_install  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
VERSION = "v24.19.0"
TOP = f"node-{VERSION}-linux-x64"
# A stand-in node: versions, the ABI probe, the require check and `npm ci` (run through it).
FAKE_NODE = b"#!/bin/sh\ncase \"$1\" in --version) echo v24.19.0 ;; -p) echo 137 ;; esac\nexit 0\n"
FAKE_NPM = b"#!/usr/bin/env node\n"
KOREAN_OFF = "session shell: 패널 꺼짐 — Node가 없습니다."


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
        self.assertEqual(entry.MIN_NODE, node_runtime.MIN_NODE)


if __name__ == "__main__":
    unittest.main()
