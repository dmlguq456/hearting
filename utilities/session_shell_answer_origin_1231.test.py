#!/usr/bin/env python3
"""12-31 ("난 답변 한적이 없는데?"): an answer keeps where and how it was given, so one the person never meant can be
traced: the window, the way its question popup came up, whether they picked it themselves, how long it stood open.

A real shell in a private tmux (synthetic native and backend); one `send-keys` is one read of the host.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
CHOICES = ["둘 다 시작", "하나만 시작", "기다리기"]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Window:
    """One shell on a private tmux, its panel holding a question whose recommended choice is the first."""

    def __init__(self, case, env, cols, rows, sid, harness, fixture):
        self.case, self.sid, self.asked, self.harness, self.server = case, sid, 0, harness, None
        (case / "project").mkdir(parents=True)
        self.questions = case / "questions.json"
        self.questions.write_text("{}")
        code = fixture.BACKEND.format(python=sys.executable, utilities=str(ROOT / "utilities"),
                                      tools=str(ROOT / "tools"), sid=sid, questions=str(self.questions))
        code = code.replace("raise SystemExit(m._backend())",
            "def answer(binding, request):\n    with open(" + repr(str(case / "answers")) +
            ", 'a') as log: log.write(json.dumps(request, ensure_ascii=False)+'\\n')\n" +
            "    return {'ok': True, 'state': 'submitted'}\n" +
            "m._block_answer=answer\nprojection=m.panel_projection\n" +
            "def watched(*args, **kwargs):\n    value = projection(*args, **kwargs)\n" +
            "    value['watch'] = [" + repr(str(self.questions)) + ", *value.get('watch', [])]\n" +
            "    value['panel']['now'] = value['panel'].get('now') or 'fixture work'\n" +
            "    return value\n" +
            "m.panel_projection=watched\nraise SystemExit(m._backend())")
        backend = case / "backend"
        backend.write_text(code)
        backend.chmod(0o700)
        config = dict(sid=sid, backend=str(backend), socket=str(case / "tmux.sock"), frames=str(case / "frames"),
                      output=str(case / "output"), received=str(case / "received"),
                      native_output=str(case / "native-output"), state=str(case / "state"))
        (case / "state").write_text("idle")
        (case / "config").write_text(json.dumps(config))
        (case / "native.py").write_text(harness.NATIVE)
        (case / "preload.cjs").write_text(harness.PRELOAD)
        self.env = dict(env, LOOP_CONFIG=str(case / "config"), NODE_OPTIONS="--require " + str(case / "preload.cjs"),
                        TERM="xterm-256color")
        self.tmux("new-session", "-d", "-s", "qi", "-x", str(cols), "-y", str(rows), "-c", str(case / "project"),
                  shlex.join([sys.executable, str(SHELL / "entry.py"), "claude", sys.executable, str(case / "native.py")]))
        self.server = int(self.tmux("display-message", "-p", "#{pid}").strip())
        self.until(lambda rows: any("READY" in row for row in rows), "the native")

    def tmux(self, *args):
        return subprocess.check_output(["tmux", "-S", str(self.case / "tmux.sock"), "-f", "/dev/null", *args],
                                       env=self.env, stderr=subprocess.STDOUT, text=True, timeout=10)

    def screen(self):
        return self.tmux("capture-pane", "-p", "-t", "qi:0.0").splitlines()

    def until(self, seen, what):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            rows = self.screen()
            if seen(rows):
                return rows
            time.sleep(.08)
        raise AssertionError("missing " + what + ":\n" + "\n".join(self.screen()))

    def send(self, keys, wait=.5):
        self.tmux("send-keys", "-t", "qi:0.0", "-H", *[f"{byte:02x}" for byte in keys.encode()])
        time.sleep(wait)

    def answers(self):
        path = self.case / "answers"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def ask(self):
        self.asked += 1
        words = f"장면 질문 {self.asked:02d}"
        question = dict(id="q", question=words, free_text=True, choices=CHOICES, recommended=0)
        fresh = self.questions.with_name("questions.next")           # replaced whole: never read half written
        fresh.write_text(json.dumps({self.sid: [dict(id=f"fixture-{self.asked}", revision=f"{self.asked:064x}",
                                                     answerable=True, questions=[question])]}))
        os.replace(fresh, self.questions)
        self.until(lambda rows: any(words in row for row in rows), "the question in the panel")
        return len(self.answers())

    def popup(self, word):
        """Whether the popup standing is the one named ``word`` (its first row)."""
        return lambda rows: any("╭─" in row and word in row for row in rows)

    def press(self, words):
        """The left button on the first row showing ``words``."""
        y, row = next((y, row) for y, row in enumerate(self.screen()) if words in row)
        x = sum(2 if ord(c) > 0x2e7f else 1 for c in row[:row.index(words)]) + 1
        for end in "Mm":
            self.send(f"\x1b[<0;{x + 1};{y + 1}{end}", wait=.1)

    def close(self):
        self.harness.end_window(self.server, self.case / "config")


class WindowCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("tmux"):
            raise unittest.SkipTest("tmux unavailable")
        cls.harness = load("ao_harness", ROOT / "utilities/session_shell_question_input.test.py")
        cls.fixture = load("ao_backend", ROOT / "utilities/session_shell_wait_blink_pty.test.py")
        temp = tempfile.TemporaryDirectory(prefix="ao-")
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.env = load("ao_isolation", ROOT / "tools/run-tests.py").build_isolated_env(cls.root, repo_root=ROOT)
        cls.env.update(CLAUDE_CONFIG_DIR=str(cls.root / "native-config"), npm_config_userconfig=str(cls.root / "npmrc"),
                       npm_config_cache=str(cls.root / "npm-cache"), npm_config_devdir=str(cls.root / "npm-devdir"))
        (cls.root / "npmrc").write_text("")
        sys.path[:0] = [str(ROOT / "tools/install")]
        import session_shell_install
        with mock.patch.dict(os.environ, cls.env, clear=True):
            session_shell_install.prepare_assets()
        policy = Path(cls.env.get("XDG_CONFIG_HOME", str(Path(cls.env["HOME"]) / ".config"))) / "hearting/session-shell.json"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps(dict(enabled=True, layout="bottom", side_width=40, side_min_columns=132,
                                          shade="none", theme="dark", rule_motion="rule")))
        policy.chmod(0o600)

    def window(self, name, cols=80, rows=36, lang="ko"):
        window = Window(self.root / name, dict(self.env, FLEET_NOW_LANG=lang), cols, rows, self.harness.SID,
                        self.harness, self.fixture)
        self.addCleanup(window.close)
        return window


class WindowEndTest(unittest.TestCase):
    def test_closing_waits_for_a_process_that_still_writes_into_the_folder(self):
        harness = load("ao_harness", ROOT / "utilities/session_shell_question_input.test.py")
        late = ("import pathlib, signal, sys, time\n"
                "def ending(*_):\n"
                "    for n in range(20): pathlib.Path(sys.argv[1], str(n)).touch(); time.sleep(.02)\n"
                "    sys.exit()\n"
                "signal.signal(signal.SIGTERM, ending); print('up', flush=True); time.sleep(60)")
        with tempfile.TemporaryDirectory(prefix="ao-end-") as folder:
            config = Path(folder) / "config"
            process = subprocess.Popen([sys.executable, "-c", late, folder], env=dict(os.environ, LOOP_CONFIG=str(config)),
                                       stdout=subprocess.PIPE, text=True)
            self.addCleanup(process.wait)
            self.addCleanup(process.stdout.close)
            process.stdout.readline()
            other = subprocess.Popen(["sleep", "60"], env=dict(os.environ, LOOP_CONFIG=str(config) + "-other"))
            self.addCleanup(other.wait)
            self.addCleanup(other.kill)
            harness.end_window(process.pid, config)
            self.assertTrue((Path(folder) / "19").exists(), "it was let finish")
            self.assertIsNone(other.poll(), "another window's process is left alone")


class AnswerOriginTest(WindowCase):
    def test_an_answer_says_how_its_popup_came_up_and_whether_it_was_picked(self):
        window = self.window("origin")

        def sent(count):
            window.until(lambda _rows: len(window.answers()) > count, "the answer")
            (answer,) = window.answers()[count:]
            via = answer["via"]
            self.assertEqual(set(via), {"opened", "picked", "after_ms"})
            self.assertGreaterEqual(via["after_ms"], 100)
            self.assertLess(via["after_ms"], 60000)
            return via["opened"], via["picked"], answer["answers"]["q"]
        count = window.ask()
        window.send("\x1d")
        window.until(window.popup("▶"), "the question popup")
        window.send("2")
        window.send("\r")
        self.assertEqual(sent(count), ("key", True, [CHOICES[1]]))
        count = window.ask()
        window.press("장면 질문")
        window.until(window.popup("▶"), "the question popup")
        window.send("\x1b[B")
        window.send("\r")
        self.assertEqual(sent(count), ("row", True, [CHOICES[1]]))
        # Enter on the default, on a popup the arrows brought up from another one: the person picked nothing.
        count = window.ask()
        window.press("fixture work")
        window.until(window.popup("NOW"), "the NOW popup")
        window.send("\x1b[C")
        window.until(window.popup("▶"), "the question popup")
        window.send("\r")
        self.assertEqual(sent(count), ("arrows", False, [CHOICES[0]]))


if __name__ == "__main__":
    unittest.main()
