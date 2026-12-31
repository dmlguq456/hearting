#!/usr/bin/env python3
"""12-31 ("난 답변 한적이 없는데?"): an answer keeps where and how it was given, so one the person never meant can be
traced: the window, the way its question popup came up, whether they picked it themselves, how long it stood open.

A real shell in a private tmux (synthetic native and backend); one `send-keys` is one read of the host.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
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
        self.case, self.sid, self.asked = case, sid, 0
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
        with contextlib.suppress(Exception):
            self.tmux("kill-server")


class WindowCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("tmux"):
            raise unittest.SkipTest("tmux unavailable")
        cls.harness = load("ao_harness", ROOT / "utilities/session_shell_question_input.test.py")
        cls.fixture = load("ao_backend", ROOT / "utilities/session_shell_wait_blink_pty.test.py")
        temp = tempfile.TemporaryDirectory(prefix="ao-", ignore_cleanup_errors=True)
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
        window.send("\r")
        self.assertEqual(sent(count), ("arrows", False, [CHOICES[0]]))


class NothingChosenYetTest(WindowCase):
    """12-31: the popup opens with nothing chosen; an Enter given before choosing or writing anything never sends."""
    AGAIN = "Enter 한 번 더: 보내기"

    def test_an_enter_nobody_aimed_at_the_question_sends_nothing(self):
        window = self.window("nothing")

        def row(words):
            return next((line for line in window.screen() if words in line and "│ " in line), "")

        def opened():
            window.until(window.popup("▶"), "the question popup")
            self.assertNotIn("▶", row(CHOICES[0]), "nothing is chosen yet")
            self.assertIn("(추천)", row(CHOICES[0]))
            self.assertIn("Enter 추천 고르기", "\n".join(window.screen()))
            self.assertNotIn(self.AGAIN, "\n".join(window.screen()))

        def first_enter(keys="\r"):
            window.send(keys)
            window.until(lambda rows: any(self.AGAIN in line for line in rows), "the word for the second Enter")
            self.assertIn("▶", row(CHOICES[0]))
            self.assertEqual(window.answers()[count:], [])

        # A press on the panel's row, then Enter: it stands on the recommended choice; Enter again sends it.
        count = window.ask()
        window.press("장면 질문")
        opened()
        first_enter()
        window.send("\r")
        self.assertEqual([one["answers"]["q"] for one in window.answers()[count:]], [[CHOICES[0]]])

        # Its number, then Enter: at once.
        count = window.ask()
        window.press("장면 질문")
        opened()
        window.send("1")
        window.send("\r")
        self.assertEqual([one["answers"]["q"] for one in window.answers()[count:]], [[CHOICES[0]]])

        # From NOW by an arrow, then Enter, even held down: nothing. Closed and opened again it starts over.
        count = window.ask()
        window.press("fixture work")
        window.until(window.popup("NOW"), "the NOW popup")
        window.send("\x1b[C")
        opened()
        first_enter("\r\r\r\r")
        window.send("\x1d")
        window.until(lambda rows: not window.popup("▶")(rows), "the popup closed")
        window.send("\x1d")
        opened()
        first_enter()
        # An arrow after it is a choice of the person's own.
        window.send("\x1b[B")
        self.assertNotIn(self.AGAIN, "\n".join(window.screen()))
        window.send("\r")
        self.assertEqual([(one["answers"]["q"], one["via"]["picked"]) for one in window.answers()[count:]],
                         [([CHOICES[1]], True)])
        # Words after it go alone, and the choice it stood on is no longer marked while they are written.
        count = window.ask()
        window.press("장면 질문")
        opened()
        first_enter()
        window.send("기다려")
        window.until(lambda rows: any("› 기다려" in line for line in rows), "the words written")
        self.assertNotIn("▶", row(CHOICES[0]))
        window.send("\r")
        self.assertEqual([(one["answers"]["q"], one["via"]["picked"]) for one in window.answers()[count:]],
                         [(["기다려"], True)])


class OnlyWhatThePersonGaveTest(unittest.TestCase):
    """Review of #3319: the choice a first Enter stands on is not the person's. What they do next never sends it along,
    and choosing it themselves then counts as choosing it. The popup's own code, one read per key."""
    A, B, C = CHOICES
    WROTE = "기다려"
    CLOSED = ["\x1d", "open"]
    PASTE = "\x1b[200~" + WROTE + "\r\x1b[201~"
    ONE, SEVERAL = {}, {"multi": True}

    CODE = """
    const create=require(process.argv[1]),runs=JSON.parse(process.argv[2]);
    console.log(JSON.stringify(runs.map(([question,keys])=>{
      const sent=[],popup=create({changed(){},action(){},heldEnter:-1,answer:async x=>(sent.push([x.answers.q,x.via.picked]),{state:'submitted'})});
      popup.update([{id:'sample',revision:'a',answerable:true,questions:[{id:'q',question:'시작할까요?',free_text:true,recommended:0,...question}]}],'',{});
      popup.enter('','key');
      for(const key of keys){const [name,at]=key.split(' ');
        if(name==='open')popup.enter('','key');else if(name==='click')popup.choose(Number(at));
        else if(name==='write')popup.write();else if(name==='wheel')popup.wheel(1);else popup.input(Buffer.from(key));}
      return sent;})));
    """

    def check(self, rows):
        """Each row: the question, the keys, and what was sent with whether the person picked it (None: nothing)."""
        runs = [[dict(question, choices=CHOICES), keys] for question, keys, _want in rows]
        out = subprocess.run(["node", "-e", self.CODE, str(SHELL / "block-input.cjs"), json.dumps(runs)],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        for (question, keys, want), sent in zip(rows, json.loads(out.stdout), strict=True):
            with self.subTest(question=question, keys=keys):
                self.assertEqual(sent, [] if want is None else [list(want)])

    def test_the_three_the_review_found(self):
        self.check([(self.ONE, ["\r", self.WROTE, "\r"], ([self.WROTE], True)),
                    (self.ONE, ["\r", "1", "\r"], ([self.A], True)),
                    (self.SEVERAL, ["\x1b[B", *self.CLOSED, "\r"], None)])

    def test_every_key_that_can_follow_the_first_enter(self):
        A, B, C, wrote, up, down = self.A, self.B, self.C, self.WROTE, "\x1b[A", "\x1b[B"
        both = [([], ([A], False)), (["1"], ([A], True)), (["1", "1"], None), (["2"], ([B], True)),
                ([down], ([B], True)), ([up], ([A], True)), ([wrote], ([wrote], True)),
                ([self.PASTE], ([wrote + "\n"], True)), (["\x1b\r"], None), (["\x7f"], None),
                (["\t"], None), (["\t", "\x1b[Z"], None), (self.CLOSED, None),
                (["click 0"], ([A], True)), (["click 1"], ([B], True)), (["write"], None),
                (["write", wrote], ([wrote], True)), (["wheel"], ([A], False)), (["\x1b[6~"], ([A], False)),
                (["\x1b[C"], ([A], False))]
        # Space turns the cursor's one on where several may be chosen; elsewhere it starts a (blank) note.
        for question, more in ((self.ONE, [([" "], None)]), (self.SEVERAL, [([" "], ([A], True))])):
            self.check([(question, ["\r", *keys, "\r"], want) for keys, want in both + more])
            # The recommended one last: the next ↓ is onto the answer row.
            last = dict(question, recommended=2)
            self.check([(last, ["\r", down, "\r"], None), (last, ["\r", down, wrote, "\r"], ([wrote], True)),
                        (last, ["\r", wrote, "\r"], ([wrote], True)), (last, ["\r", "3", "\r"], ([C], True))])

    def test_opened_again_a_place_or_an_answer_left_there_waits_for_the_second_enter(self):
        down, wrote = "\x1b[B", self.WROTE
        self.check([(self.SEVERAL, [down, *self.CLOSED, "\r", "\r"], ([self.B], False)),
                    (self.SEVERAL, [down, *self.CLOSED, "\r", wrote, "\r"], ([wrote], True)),
                    (self.ONE, ["2", *self.CLOSED, "\r"], None), (self.ONE, ["2", *self.CLOSED, "\r", "\r"], ([self.B], True)),
                    (self.ONE, [wrote, *self.CLOSED, "\r"], None), (self.ONE, [wrote, *self.CLOSED, "\r", "\r"], ([wrote], True))])

    def test_a_choice_left_off_does_not_go_with_what_was_written(self):
        self.check([(self.SEVERAL, [self.WROTE, "\x1b[A", "\x1b[A", "\r"], ([self.WROTE], True)),
                    (self.SEVERAL, [self.WROTE, "\x1b[A", "\x1b[A", " ", "\r"], ([self.C, self.WROTE], True))])


if __name__ == "__main__":
    unittest.main()
