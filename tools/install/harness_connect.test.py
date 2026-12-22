#!/usr/bin/env python3
"""`hearting connect` / `disconnect`, and what a first policy file connects."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import dispatch_settings
import distribution
import fixture_env
import harness_connect
import installer
import routing_config

ALL = ("claude", "codex", "opencode")
VERSION = {"claude": "2.1.80 (Claude Code)", "codex": "codex-cli 0.48.0", "opencode": "1.4.2"}
SIGNED = {"claude": """echo '{"loggedIn": true}'""", "codex": "echo 'Logged in using ChatGPT'",
          "opencode": "echo '\u25cf  go api'"}   # (OpenCode 1; for 2 the check reads its login table and calls nothing)
OUT = {"claude": """echo '{"loggedIn": false}'; exit 1""", "codex": "echo 'Not logged in'; exit 1",
       "opencode": "echo 'No credentials'"}


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="harness-connect-test-")
        self.addCleanup(self.tmp.cleanup)
        env = fixture_env.build_environment(Path(self.tmp.name), ROOT)
        fixture_env.prepare_environment(env)
        self.bin = Path(self.tmp.name) / "cli"
        self.bin.mkdir()
        env.update(PATH=f"{self.bin}:/usr/bin:/bin", FLEET_NOW_LANG="ko")
        env.pop("DISPATCH_DEFAULTS_CONFIG", None)
        env.pop("OPENCODE_RUNTIME_VERSION", None)
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.path = Path(env["XDG_CONFIG_HOME"]) / "hearting" / "dispatch-defaults.yaml"
        self.activated = []

    def cli(self, name, signed=True):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\ncase \"$1\" in --version) echo '{VERSION[name]}';; "
                        f"*) {(SIGNED if signed else OUT)[name]};; esac\n")
        path.chmod(0o755)

    def policy(self, enabled, text=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text or routing_config.render(enabled))

    def read(self):
        return dispatch_settings._defaults_module().parse_yaml_subset(self.path.read_text())

    def enabled(self):
        return self.read()["harnesses"]["enabled"]

    def connect(self, name, files=ALL, code=0):
        def activate(runtime):
            self.activated.append(runtime)
            return {"exit": code, "lines": ["what went wrong"] if code else []}
        return harness_connect.connect(name, files, activate)

    def findings(self):
        return subprocess.run(
            [sys.executable, str(ROOT / "utilities/dispatch-defaults.py"), "validate", "--config", str(self.path)],
            text=True, capture_output=True, check=True).stdout

    # -- the table ------------------------------------------------------------------------
    def test_the_table_reads_install_sign_in_and_connection_apart(self):
        self.cli("claude")
        self.cli("codex", signed=False)
        self.policy(["claude"])
        shown = harness_connect.status(ALL)
        self.assertEqual(shown["exit"], 0)
        head, claude, codex, opencode, *hints = shown["lines"]
        self.assertEqual(head.split(), ["하네스", "설치", "로그인", "하팅에", "연결"])
        self.assertEqual(claude.split(), ["claude", "✓", "2.1.80", "✓", "●", "연결됨"])
        self.assertEqual(codex.split(), ["codex", "✓", "0.48.0", "✕", "○", "끊김"])
        self.assertEqual(opencode.split(), ["opencode", "—", "없음", "—", "—"])
        self.assertEqual(hints, ["  codex는 로그인이 필요합니다: codex login 뒤 hearting connect codex"])
        self.assertNotIn("\x1b", "".join(shown["lines"]))
        self.assertIn("\x1b[32m✓", harness_connect.status(ALL, color=True)["lines"][1])

    def test_each_row_says_the_one_thing_in_the_way(self):
        row = {"installed": True, "version": "1.2", "signed_in": True, "connected": True, "files": True}
        t = harness_connect.translator()
        for name in ALL:
            for change, said in (
                    ({}, None), ({"connected": False}, f"연결할 수 있습니다: hearting connect {name}"),
                    ({"files": False}, "하팅 쪽 파일이 없습니다"), ({"signed_in": None}, "확인하지 못했습니다"),
                    ({"signed_in": False}, "로그인이 없어 일을 맡지 못합니다: " + harness_connect.LOGIN[name]),
                    ({"installed": False, "signed_in": None}, f"hearting disconnect {name}"),
                    ({"installed": False, "signed_in": None, "connected": False}, None)):
                with self.subTest(name=name, change=change):
                    hint = harness_connect._hint({"harness": name, **row, **change}, t)
                    self.assertIn(said, hint) if said else self.assertIsNone(hint)

    def test_the_settings_window_reads_the_same_rows_and_lines(self):
        for name in ALL:
            self.bin = Path(self.tmp.name) / f"cli-{name}"      # a folder of its own: this CLI is not there yet
            self.bin.mkdir()
            with self.subTest(name=name), mock.patch.dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin"):
                other = next(h for h in ALL if h != name)
                self.cli(other)
                self.policy([other])
                self.assertEqual({key: harness_connect.readings(ALL)[name][key] for key in ("installed", "connected", "why", "login")},
                                 {"installed": False, "connected": False, "why": "absent", "login": harness_connect.LOGIN[name]})
                self.assertIn(harness_connect.readings(ALL)[name]["hint"], self.connect(name)["lines"][0])   # what connect would say
                self.cli(name, signed=False)
                read = harness_connect.readings(ALL)[name]
                self.assertEqual(read["why"], "login")
                self.assertIn("  " + read["hint"], harness_connect.status(ALL)["lines"])
                self.cli(name)
                self.assertEqual(harness_connect.readings(ALL)[name]["why"], "ready")
                self.connect(name)
                self.assertEqual([harness_connect.readings(files)[name]["why"] for files in (ALL, (other,))], [None, "files"])
        self.policy([], text="schema_version: 3\nharnesses:\n  enabled: []\n")
        self.assertEqual(harness_connect.readings(ALL), {})

    def test_a_cli_that_does_not_answer_is_unknown_not_signed_out(self):
        self.cli("claude")
        with mock.patch.object(harness_connect, "_signed_in", return_value=None):
            self.policy(["claude"])
            self.assertIn("확인하지 못했습니다", harness_connect.status(ALL)["lines"][-1])
            self.policy(["codex"])
            self.assertEqual(self.connect("claude")["status"], "connected")   # the person asked; dispatch checks again

    def test_a_broken_policy_is_named(self):
        self.policy([], text="schema_version: 3\nharnesses:\n  enabled: []\n")
        shown = harness_connect.status(ALL)
        self.assertEqual((shown["exit"], shown["status"]), (1, "failed"))
        self.assertIn("harnesses.enabled", shown["lines"][0])

    # -- connect and disconnect -----------------------------------------------------------
    def test_disconnect_and_connect_round_trip_every_harness_and_keep_the_file(self):
        text = routing_config.render(ALL).replace(
            "enabled: [claude, codex, opencode]", "enabled: [claude, codex, opencode]   # mine") + "# my note\n"
        for name in ALL:
            with self.subTest(name=name):
                self.cli(name)
                self.policy(ALL, text)
                gone = harness_connect.disconnect(name)
                self.assertEqual((gone["status"], gone["exit"]), ("disconnected", 0))
                self.assertEqual(self.enabled(), [other for other in ALL if other != name])
                rest = [line for line in self.path.read_text().splitlines() if "enabled:" not in line]
                self.assertEqual(rest, [line for line in text.splitlines() if "enabled:" not in line])
                self.assertIn("# mine", self.path.read_text())
                self.assertNotIn("warning=", self.findings())       # its rows wait; that is no finding
                self.assertEqual(harness_connect.disconnect(name)["status"], "unchanged")
                back = self.connect(name)
                self.assertEqual((back["status"], back["exit"]), ("connected", 0))
                self.assertEqual(len(back["lines"]), 2)             # its rows were there: nothing was added
                self.assertEqual(self.path.read_text(), text)       # the list too: its order breaks ties
                self.assertEqual(self.connect(name)["status"], "unchanged")

    def test_a_list_in_an_order_of_its_own_keeps_it_and_the_new_name_goes_last(self):
        self.cli("codex")
        self.policy(None, routing_config.render(ALL).replace("[claude, codex, opencode]", "[opencode, claude]", 1))
        self.connect("codex")
        self.assertEqual(self.enabled(), ["opencode", "claude", "codex"])

    def test_the_last_one_stays(self):
        self.policy(["codex"])
        before = self.path.read_bytes()
        kept = harness_connect.disconnect("codex")
        self.assertEqual((kept["status"], kept["reason"], kept["exit"]), ("blocked", "last-connected", 3))
        self.assertEqual(self.path.read_bytes(), before)

    def test_connect_needs_the_cli_and_its_sign_in(self):
        self.policy(["claude"])
        before = self.path.read_bytes()
        for name in ("codex", "opencode"):
            missing = self.connect(name)
            self.assertEqual((missing["reason"], missing["exit"]), ("not-installed", 3))
            self.cli(name, signed=False)
            out = self.connect(name)
            self.assertEqual((out["reason"], out["exit"]), ("not-signed-in", 3))
            self.assertIn(harness_connect.LOGIN[name], out["lines"][0])
        self.assertEqual(self.path.read_bytes(), before)

    def test_connect_puts_heartings_own_files_in_place_first(self):
        self.cli("codex")
        self.policy(["claude"])
        failed = self.connect("codex", files=("claude",), code=3)
        self.assertEqual((failed["reason"], self.enabled()), ("files", ["claude"]))
        self.assertIn("  what went wrong", failed["lines"])
        self.assertEqual(self.connect("codex", files=("claude",))["status"], "connected")
        self.assertEqual(self.activated, ["codex", "codex"])

    def test_a_harness_the_file_never_placed_gets_the_rows_of_a_first_file(self):
        for first, name in ((["claude"], "codex"), (["codex"], "claude"), (["opencode"], "claude"),
                            (["claude", "codex"], "opencode")):
            with self.subTest(first=first, name=name):
                self.cli(name)
                self.policy(first)
                self.assertIn("기본 자리", self.connect(name)["lines"][2])
                module = dispatch_settings._defaults_module()
                self.assertEqual({**self.read(), "harnesses": None},
                                 {**module.parse_yaml_subset(routing_config.render([*first, name])), "harnesses": None})
                self.assertNotIn("warning=", self.findings())

    def test_changed_tiers_and_cells_stay_and_the_new_name_goes_last(self):
        self.cli("codex")
        text = routing_config.render(["claude", "opencode"])
        text = text.replace("  light:\n    primary: [claude, opencode]\n    relief: []",
                            "  light:\n    primary: [opencode]\n    relief: [claude]")
        text = text.replace("    owner: claude\n", "    owner: claude\n    worker: opencode\n")
        self.policy(None, text)
        self.connect("codex")
        now = self.read()
        self.assertEqual(now["profiles"]["light"]["primary"], ["opencode", "codex"])
        self.assertEqual(now["profiles"]["light"]["relief"], ["claude"])
        self.assertEqual(now["profiles"]["deep"]["primary"], ["claude", "codex"])
        self.assertEqual(now["allocation"]["depth_affinity"], {"owner": "claude", "worker": "opencode"})

    def test_a_save_made_meanwhile_is_not_undone(self):
        self.cli("opencode")
        self.policy(["claude", "codex"])
        real = dispatch_settings.safe_fs.TargetLock

        def late(path):
            text = self.path.read_text()
            self.path.write_text(text.replace("enabled: [claude, codex]", "enabled: [codex]"))
            return real(path)
        with mock.patch.object(dispatch_settings.safe_fs, "TargetLock", side_effect=late):
            self.connect("opencode")
        self.assertEqual(self.enabled(), ["codex", "opencode"])

    # -- the command ----------------------------------------------------------------------
    def test_the_command_line(self):
        self.cli("claude")
        self.cli("codex")
        self.policy(["claude", "codex"])

        def run(*args):
            done = subprocess.run(["sh", str(HERE / "harness.sh"), *args], text=True, capture_output=True)
            return done.returncode, done.stdout
        code, out = run("disconnect", "codex", "--json")
        self.assertEqual((code, json.loads(out)["status"]), (0, "disconnected"))
        code, out = run("connect", "--json")
        self.assertEqual({row["harness"]: row["connected"] for row in json.loads(out)["harnesses"]},
                         {"claude": True, "codex": False, "opencode": False})
        self.assertEqual(run("disconnect", "claude")[0], 3)
        self.assertEqual(run("disconnect")[0], installer.EXIT_USAGE)
        self.assertEqual(run("connect", "gemini")[0], installer.EXIT_USAGE)

    # -- an install from before the policy file --------------------------------------------
    def installed(self, *names):
        for name in names:
            record = installer.paths.harness_state_dir(name, "global") / "activation.json"
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text("{}")

    def test_connecting_one_more_keeps_the_ones_already_in_use(self):
        for name in ALL:
            self.cli(name)
        self.installed("claude", "codex")

        def activate(name):
            self.installed(name)
            installer._ensure_routing([name])
            return {"exit": 0}
        added = harness_connect.connect("opencode", ("claude", "codex"), activate)
        self.assertEqual((added["status"], self.enabled()), ("connected", list(ALL)))

    def install(self, *names):
        driver = mock.Mock()
        driver.install.side_effect = lambda *args, **kwargs: self.installed(*names) or {"actions": [], "blocked": False}
        with mock.patch.object(installer, "get_driver", return_value=driver), \
                mock.patch.object(installer.bootstrap, "restore_memory", return_value={"action": "skipped", "detail": ""}), \
                mock.patch.object(installer.bootstrap, "install_launchers", return_value=[]), \
                mock.patch.object(installer, "_ensure_session_shell"), \
                mock.patch.object(installer.host_probes, "run", return_value=[]), \
                mock.patch.object(installer.node_runtime, "ensure_node",
                                  return_value={"id": "host.node-runtime", "status": "ok", "detail": ""}):
            return installer.cmd_install(installer.build_parser().parse_args(
                ["install", *(part for name in names for part in ("--runtime", name)), "--yes"]))

    def test_only_a_first_install_picks_by_sign_in(self):
        self.cli("claude")
        self.cli("codex", signed=False)
        self.assertEqual(self.install("claude", "codex")["exit"], 0)
        self.assertEqual(self.enabled(), ["claude"])
        # destructive-ok: reason=stand in for an older install that never had the file; boundary=the policy file under this test's temporary HOME
        self.path.unlink()
        self.assertEqual(self.install("claude", "codex")["exit"], 0)
        self.assertEqual(self.enabled(), ["claude", "codex"])

    def test_adding_a_runtime_to_an_older_install_keeps_the_others(self):
        for name in ALL:
            self.cli(name)
        self.installed("claude", "codex")
        self.install("opencode")
        self.assertEqual(self.enabled(), list(ALL))

    def test_the_release_installer_knows_an_older_install(self):
        self.assertFalse(distribution._runtime_installed())
        for name in ALL:
            for record in ("activation.json", "manifest.json"):
                with self.subTest(name=name, record=record), tempfile.TemporaryDirectory() as home, \
                        mock.patch.object(distribution, "_runtime_home", side_effect=lambda runtime: Path(home) / runtime):
                    self.assertFalse(distribution._runtime_installed())
                    (Path(home) / name / ".harness").mkdir(parents=True)
                    (Path(home) / name / ".harness" / record).write_text("{}")
                    self.assertTrue(distribution._runtime_installed())

    # -- a first install ------------------------------------------------------------------
    def test_activation_asks_no_cli_and_the_install_then_connects_what_is_signed_in(self):
        self.cli("claude")
        self.cli("codex", signed=False)
        with mock.patch.object(harness_connect, "probe", side_effect=AssertionError("asked")):
            made = routing_config.ensure(ALL)
        self.assertEqual((made["status"], self.enabled()), ("created", ["claude", "codex"]))
        lines = harness_connect.first(ALL, ALL)["lines"]
        self.assertEqual(self.enabled(), ["claude"])
        self.assertIn("설치와 로그인이 확인된 것을 연결했습니다: claude", lines[-2])
        self.assertIn("codex login", lines[-3])
        self.assertNotIn("warning=", self.findings())

    def test_only_the_runtimes_being_installed_are_connected(self):
        self.cli("claude")
        self.cli("codex")
        routing_config.ensure(["claude"])
        harness_connect.first(["claude"], ALL)
        self.assertEqual(self.enabled(), ["claude"])

    def unconfirmed(self, present, expected):
        for name in present:
            self.cli(name, signed=False)
        routing_config.ensure(ALL)
        before = self.path.read_bytes()
        self.assertIn("로그인이 확인된 것이 없어", harness_connect.first(ALL, ALL)["lines"][-2])
        self.assertEqual((self.path.read_bytes(), self.enabled()), (before, expected))

    def test_with_no_sign_in_confirmed_the_file_stays_and_the_install_says_so(self):
        self.unconfirmed(("claude", "codex"), ["claude", "codex"])

    def test_with_no_cli_here_the_file_stays_and_the_install_says_so(self):
        self.unconfirmed((), list(ALL))

    def test_the_release_installer_connects_only_for_a_file_it_just_made(self):
        self.cli("codex")
        routing_config.ensure(ALL)
        for row, asked in (({"status": "preserved"}, False), ({"status": "created"}, True)):
            for report in ({"runtimes": [{"routing_config": row}]}, {"routing_config": row}):
                with self.subTest(report=report):
                    lines = distribution._first_connection(ROOT, {"runtimes": ["codex"], "report": report})
                    self.assertEqual(bool(lines), asked)
        self.assertIn("codex", lines[-2])
        broken = {"runtimes": ["codex"], "report": {"routing_config": {"status": "created"}}}
        said, = distribution._first_connection(Path(self.tmp.name), broken)
        self.assertIn("harness connection: unchanged", said)


if __name__ == "__main__":
    unittest.main()
