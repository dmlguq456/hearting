import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
"""The person's own check of this device, through the commands a person types.

A stand-in `mem.py` answers the join, and the check is a real script the command starts.
"""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import textwrap
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixture_env  # noqa: E402
import installer  # noqa: E402
import personal_setup  # noqa: E402

JOINED = '{"status": "ok", "migration_state": "active", "reason": "joined", "sync_exit_code": 0}'
REFUSED = '{"status": "hard-failure", "migration_state": "legacy", "reason": "store-not-empty"}'
FINDINGS = """\
    print("differs ~/.example/rules.md")
    print("missing plugin example-guard")
    print("optional tool example-viewer")
    raise SystemExit(1)
"""


class PersonalSetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="personal-setup-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        stand_in = self.root / "agent-home"
        self.mem = stand_in / "tools" / "memory" / "mem.py"
        self.mem.parent.mkdir(parents=True)
        self.mem_answers(JOINED)
        env = fixture_env.build_environment(self.root, stand_in)
        env.pop("HEARTING_PERSONAL_SETUP_CHECK", None)
        env["FLEET_NOW_LANG"] = "ko"
        fixture_env.prepare_environment(env)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.home = Path(env["HOME"])
        self.setting = Path(env["XDG_CONFIG_HOME"]) / "hearting" / "personal-setup.json"
        self.assertTrue(self.setting.is_relative_to(self.root))
        self.runs = self.home / "runs.log"

    def mem_answers(self, answer, code=0):
        self.mem.write_text(f"print({answer!r})\nraise SystemExit({code})\n", encoding="utf-8")

    def set_command(self, *command):
        self.setting.parent.mkdir(parents=True, exist_ok=True)
        self.setting.write_text(json.dumps({"command": list(command)}), encoding="utf-8")

    def set_check(self, body):
        script = self.home / "my check.py"
        script.write_text("import os, subprocess, sys, time\n"
                          f"open({str(self.runs)!r}, 'a').write('ran\\n')\n" + textwrap.dedent(body), encoding="utf-8")
        self.set_command(sys.executable, "~/my check.py")

    def run_command(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = installer.main(list(argv))
        return code, out.getvalue().splitlines()

    def join(self, *extra):
        return self.run_command("memory", "join", "--remote-url", "git@example.invalid:owner/repo.git", *extra)

    def runs_so_far(self):
        return len(self.runs.read_text().splitlines()) if self.runs.exists() else 0

    # ------------------------------------------------------------ join

    def test_join_runs_the_check_once_and_shows_what_it_found(self):
        self.set_check(FINDINGS)
        code, lines = self.join()
        self.assertEqual(code, 0)
        self.assertEqual(self.runs_so_far(), 1)
        self.assertEqual(lines[-5:], ["sync exit: 0",
                                      "개인 설정 점검: 다름 1 · 빠짐 1 · 선택 1",
                                      "  missing plugin example-guard",
                                      "  differs ~/.example/rules.md",
                                      "  optional tool example-viewer"])

    def test_join_on_a_new_device_says_there_is_no_check_and_where_to_name_one(self):
        code, lines = self.join()
        self.assertEqual(code, 0)
        self.assertEqual(lines[-2], "sync exit: 0")
        self.assertTrue(lines[-1].startswith("개인 설정 점검 없음"), lines)
        self.assertIn(str(self.setting), lines[-1])
        os.environ["FLEET_NOW_LANG"] = "en"
        english = self.join()[1]
        self.assertTrue(english[-1].startswith("no personal setup check"), english)
        self.assertEqual(english[:-1], lines[:-1])

    def test_whatever_the_check_does_the_join_ends_as_before(self):
        for answer, mem_code, join_code in ((JOINED, 0, 0), (REFUSED, 3, 1)):
            self.mem_answers(answer, mem_code)
            self.setting.unlink(missing_ok=True)  # destructive-ok: reason=back to a device without a check; boundary=the fixture's own setting file
            code, lines = self.join()
            plain = (code, lines[:-1])
            self.assertEqual(code, join_code)
            for body, said in ((FINDINGS, "다름 1 · 빠짐 1 · 선택 1"),
                               ("raise SystemExit(0)", "빠진 것 없음"),
                               ("raise RuntimeError('broken')", "종료 코드 1로 끝나"),
                               ("os.kill(os.getpid(), 9)", "종료 코드 137로 끝나")):
                with self.subTest(join=join_code, body=body):
                    self.set_check(body)
                    code, lines = self.join()
                    at = next(i for i, line in enumerate(lines) if line.startswith("개인 설정 점검: "))
                    self.assertEqual((code, lines[:at]), plain)
                    self.assertIn(said, lines[at])

    def test_a_check_that_does_not_end_is_stopped_and_its_children_with_it(self):
        # The check's child holds this pipe open; it reads as ended only once that child is gone too.
        pipe = self.home / "child"
        os.mkfifo(pipe)
        reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        self.set_check(f"""\
            print("missing plugin example-guard", flush=True)
            held = "import time; f = open({str(pipe)!r}, 'w'); f.write('up'); f.flush(); time.sleep(60)"
            subprocess.run([sys.executable, "-c", held])
        """)

        def read(want):
            with contextlib.suppress(BlockingIOError):
                return os.read(reader, 8) == want
            return False

        # The limit passes once the check's child is up, however slow this host is.
        clock = [0.0]

        def now():
            if read(b"up"):
                clock[0] = personal_setup.SECONDS
            return clock[0]

        with mock.patch.object(personal_setup, "time", mock.Mock(monotonic=now)):
            code, lines = self.join()
        self.assertEqual(code, 0)
        self.assertEqual(lines[-3:], ["sync exit: 0",
                                      "개인 설정 점검: 30초 안에 끝나지 않아 멈췄습니다 · 다름 0 · 빠짐 1 · 선택 0",
                                      "  missing plugin example-guard"])
        deadline = time.monotonic() + 45
        while not (gone := read(b"")) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(gone, "a child of the stopped check went on")

    def test_a_check_that_prints_without_end_is_stopped_early(self):
        self.set_check("""\
            while True:
                print("differs file " + "x" * 80)
        """)
        with mock.patch.object(personal_setup, "SECONDS", 600):
            code, lines = self.join()
        at = lines.index("sync exit: 0") + 1
        self.assertEqual((code, len(lines[at:])), (0, 22))
        self.assertTrue(lines[at].startswith("개인 설정 점검: 출력이 너무 많아 앞부분만 읽었습니다 · 다름 "), lines[at])

    def test_a_child_left_behind_neither_holds_the_check_nor_changes_its_answer(self):
        # The child keeps the check's output open, silent, until this pipe closes.
        hold, let_go = os.pipe()
        self.addCleanup(os.close, let_go)
        os.set_inheritable(hold, True)
        self.set_check(f"""\
            for n in range(3000):
                print("differs file", n)
            subprocess.Popen([sys.executable, "-c", "import os; os.read({hold}, 1)"], close_fds=False)
            raise SystemExit(1)
        """)
        real = subprocess.Popen
        with mock.patch.object(personal_setup.subprocess, "Popen",
                               lambda *a, **k: real(*a, **{**k, "pass_fds": (hold,)} if "start_new_session" in k else k)):
            code, lines = self.join()
        os.close(hold)
        self.assertEqual(code, 0)
        self.assertIn("개인 설정 점검: 다름 3000 · 빠짐 0 · 선택 0", lines)

    def test_ctrl_c_ends_the_check_and_keeps_the_join_result(self):
        self.set_check("raise SystemExit(0)")
        with mock.patch.object(personal_setup.select, "select", side_effect=KeyboardInterrupt):
            code, lines = self.join()
        self.assertEqual((code, lines[-2]), (0, "sync exit: 0"))
        self.assertIn("끝나기 전에 멈췄습니다", lines[-1])

    def test_a_command_or_file_missing_on_this_device_is_one_line(self):
        plain = self.join()[1][:-1]
        gone = self.home / "gone" / "check.py"
        for command, named in ((("~/gone/check",), self.home / "gone" / "check"),
                               (("no-such-check-program", "x"), "no-such-check-program"),
                               ((sys.executable, "~/gone/check.py"), gone),
                               (("sh", "~/gone/check.py"), gone)):
            with self.subTest(command=command):
                self.set_command(*command)
                code, lines = self.join()
                self.assertEqual((code, lines[:-1]), (0, plain))
                self.assertIn("이 기기에 없습니다", lines[-1])
                self.assertIn(str(named), lines[-1])

    def test_a_file_that_cannot_run_or_be_read_is_one_line(self):
        plain = self.join()[1][:-1]
        script = self.home / "not-executable"
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        self.set_command("~/not-executable")
        code, lines = self.join()
        self.assertEqual((code, lines[:-1]), (0, plain))
        self.assertIn("실행하지 못했습니다", lines[-1])
        for text in ("{not json", "[]", '{"command": "python3 x"}', '{"command": []}', '{"command": [1]}'):
            with self.subTest(text=text):
                self.setting.write_text(text, encoding="utf-8")
                code, lines = self.join()
                self.assertEqual((code, lines[:-1]), (0, plain))
                self.assertIn("설정을 읽지 못했습니다", lines[-1])
                self.assertEqual(self.run_command("config", "status")[0], installer.EXIT_VERIFY_FAIL)

    def test_an_error_about_a_file_it_was_given_is_not_a_missing_check(self):
        script = self.home / "my-check"
        script.write_text('#!/bin/sh\necho "error: cannot write $2"\nexit 2\n', encoding="utf-8")
        script.chmod(0o755)
        self.set_command("~/my-check", "--report", "~/gone/report.txt")
        shown = self.join()[1][-2:]
        self.assertIn("종료 코드 2로 끝나", shown[0])
        self.assertEqual(shown[1], f"  error: cannot write {self.home}/gone/report.txt")

    def test_the_command_is_shown_without_url_credentials_and_always_prints(self):
        self.set_check("print('missing tool x')\nraise SystemExit(1)")
        self.set_command(sys.executable, "~/my check.py", "https://user:hidden@example.invalid/x", "\udcff")
        for argv in (("memory", "join", "--remote-url", "git@example.invalid:owner/repo.git", "--json"),
                     ("config", "status", "--json")):
            with self.subTest(argv=argv):
                code, lines = self.run_command(*argv)
                text = "\n".join(lines)
                text.encode("utf-8")
                self.assertIn("example.invalid/x", text)
                self.assertNotIn("hidden", text)

    def test_long_output_is_cut_and_terminal_controls_are_taken_out(self):
        self.set_check("""\
            print("\\x1b[31mmissing\\x1b[0m plugin red\\x07")
            print("unheard-of kind stays")
            print("missing " + "x" * 500)
            for n in range(40):
                print("optional tool", n)
            raise SystemExit(1)
        """)
        lines = self.join()[1]
        at = lines.index("개인 설정 점검: 다름 0 · 빠짐 2 · 선택 40")
        shown = lines[at + 1:]
        self.assertEqual((shown[0], shown[2]), ("  missing plugin red", "  unheard-of kind stays"))
        self.assertEqual((len(shown[1]), shown[1][-1]), (162, "…"))
        self.assertEqual(len(shown), 21)
        self.assertTrue(shown[-1].startswith("  외 23줄"), shown[-1])
        self.assertFalse([ch for line in lines for ch in line if ord(ch) < 32])

    def test_what_is_missing_is_shown_before_a_long_list_of_files(self):
        self.set_check("""\
            for n in range(25):
                print("differs file", n)
            print("optional tool viewer")
            print("missing login example")
            raise SystemExit(1)
        """)
        shown = self.join()[1]
        shown = shown[shown.index("개인 설정 점검: 다름 25 · 빠짐 1 · 선택 1") + 1:]
        self.assertEqual(shown[:3], ["  missing login example", "  differs file 0", "  differs file 1"])
        self.assertTrue(shown[-1].startswith("  외 7줄"), shown[-1])

    def test_a_dry_run_starts_nothing(self):
        self.set_check(FINDINGS)
        code, lines = self.join("--dry-run")
        self.assertEqual((code, lines[-1]), (0, "next: rerun without --dry-run to join"))
        self.assertEqual(self.runs_so_far(), 0)

    # ------------------------------------------------------------ verify

    @contextlib.contextmanager
    def healthy_device(self):
        fine = {"ok": True, "status": "ok", "path": "x", "reading": "ok"}
        with mock.patch.object(installer.verifier, "run", return_value=[]), \
                mock.patch.object(installer.routing_config, "validate", return_value=fine), \
                mock.patch.object(installer.report_bundle_config, "validate", return_value=fine), \
                mock.patch.object(installer.user_config, "status", return_value=[fine]), \
                mock.patch.object(installer.host_probes, "probe_pyyaml",
                                  return_value={"id": "host.pyyaml", "status": "ok", "detail": "x"}), \
                mock.patch.object(installer.bootstrap, "compute_hosts_status",
                                  return_value={"status": "missing", "target": "x"}), \
                mock.patch.object(installer.bootstrap, "compute_hosts_expected", return_value=False):
            yield

    def test_verify_says_nothing_without_a_check(self):
        with self.healthy_device():
            code, lines = self.run_command("verify", "--runtime", "claude")
            data = json.loads(self.run_command("verify", "--runtime", "claude", "--json")[1][0])
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"✓ {c['id']} {c['detail']}" for c in data["checks"]])
        self.assertEqual(set(data), {"runtime", "channel", "checks", "drift", "exit", "lines"})

    def test_verify_shows_the_check_and_never_fails_for_it(self):
        with self.healthy_device():
            plain = self.run_command("verify", "--runtime", "claude")[1]
            for body, said in ((FINDINGS, "! personal-setup.check 다름 1 · 빠짐 1 · 선택 1"),
                               ("raise SystemExit(0)", "✓ personal-setup.check 빠진 것 없음"),
                               ("print('missing tool x')", "! personal-setup.check 다름 0 · 빠짐 1 · 선택 0"),
                               ("raise SystemExit(7)", "! personal-setup.check 종료 코드 7로 끝나 다 보지 못했을 수 있습니다")):
                with self.subTest(body=body):
                    self.set_check(body)
                    code, lines = self.run_command("verify", "--runtime", "claude")
                    self.assertEqual((code, lines[:len(plain)]), (0, plain))
                    self.assertEqual(lines[len(plain)], said)
                    self.assertFalse([line for line in lines if line.startswith("✗")])
            self.set_command("~/gone/check")
            code, lines = self.run_command("verify", "--runtime", "claude")
            self.assertEqual((code, len(lines)), (0, len(plain) + 1))
            self.assertIn("이 기기에 없습니다", lines[-1])

    def test_a_check_that_calls_verify_does_not_start_itself_again(self):
        self.set_check(FINDINGS)
        with self.healthy_device(), mock.patch.dict(os.environ, {"HEARTING_PERSONAL_SETUP_CHECK": "1"}):
            code, lines = self.run_command("verify", "--runtime", "claude")
        self.assertEqual((code, self.runs_so_far()), (0, 0))
        self.assertFalse([line for line in lines if "personal-setup" in line])


if __name__ == "__main__":
    unittest.main()
