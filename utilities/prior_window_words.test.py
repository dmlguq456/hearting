#!/usr/bin/env python3
"""A window the person opens anew starts with what they said in this project's closed windows.

The processes are real ones named after each harness, in a terminal or not, and each runs the one hook function all
three adapters run. Every sentence here is made up."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import pty
import re
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "tools")]

import goal_line as G  # noqa: E402
import session_tidy as st  # noqa: E402
from fleet import titles  # noqa: E402

HEAD = "이 프로젝트의 앞선 창(닫힘)에서 사용자가 한 말씀입니다 (원문):"
END = "(앞선 창의 말씀 끝)"
START = 1_798_000_000.0
# A process of a harness: it makes the hook calls it is given, or starts the server that makes them. With a terminal
# named it takes that one as its own and leaves its input and output as they are; a program of that terminal runs it.
PROCESS = """import json, os, subprocess, sys
job = json.loads(os.environ["PRIOR_JOB"])
if job.get("screen"):
    os.setsid()
    os.close(os.open(job.pop("screen"), os.O_RDWR))
    os.environ["PRIOR_JOB"] = json.dumps(job)
    if job["program"]:
        sys.exit(subprocess.run([job["harness"], *sys.argv], executable=job["python"]).returncode)
if job.get("server") and "serve" not in sys.argv:
    sys.exit(subprocess.run(["opencode", sys.argv[0], "serve", *job["server"]], executable=job["python"]).returncode)   # (its own name hides the interpreter)
sys.path.insert(0, job["utilities"])
import session_tidy
out = [session_tidy.run_hook(*call, cwd=job["cwd"], startup_context={}, deferred=[], **more) for call, more in job["calls"]]
open(job["out"], "w", encoding="utf-8").write(json.dumps(out))
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo = self.tmp / "project"
        self.repo.mkdir()
        self.script = self.tmp / "process.py"
        self.script.write_text(PROCESS, encoding="utf-8")
        clean = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "CODEX", "OPENCODE", "HERDR"))}
        env = mock.patch.dict(os.environ, {**clean, "XDG_STATE_HOME": str(self.tmp / "state"), "FLEET_NOW_LANG": "ko",
                                           "CODEX_HOME": str(self.tmp / "codex"), "AGENT_DISPATCH_JOBS": str(self.tmp / "jobs.log"),
                                           "OPENCODE_DB": str(self.tmp / "opencode.db")}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        producer = mock.patch("human_wait_state._ensure_producer")
        producer.start()
        self.addCleanup(producer.stop)
        self.numbers, self.now = 0, START

    def sid(self, harness):
        self.numbers += 1
        return f"ses_{self.numbers:08d}" if harness == "opencode" else f"11111111-aaaa-4bbb-8ccc-{self.numbers:012d}"

    def calls(self, harness, sid, texts, source="startup"):
        made = [] if harness == "opencode" else [((harness, "start", sid), {"source": source, "render_context": False})]
        made += [((harness, "prompt", sid), {"prompt_text": text}) for text in texts]
        for _call, more in made:
            self.now += 60
            more["now"] = self.now
        return made

    def process(self, harness, words, calls, *, terminal=True, server=None, env=None, cwd=None, given=None, program=False):
        """What the calls gave, made from a ``harness`` process with this command line: a window, or with ``given`` (its
        input) a command of a terminal, which a ``program`` of that terminal runs, or one without any terminal."""
        out = self.tmp / "out.json"
        job = {"utilities": str(HERE), "cwd": str(cwd or self.repo), "calls": calls, "out": str(out), "server": server,
               "python": sys.executable, "harness": harness, "program": program}
        keeper = screen = None
        if terminal and given is not None:
            keeper, screen = pty.openpty()
            job["screen"] = os.ttyname(screen)
        argv, own = [harness, str(self.script), *words], {**os.environ, **(env or {}), "PRIOR_JOB": json.dumps(job)}
        if program:
            argv[0] = "a-program"
        if terminal and given is None:
            pid, screen = pty.fork()
            if not pid:
                os.execve(sys.executable, argv, own)
            shown = b""
            try:
                while part := os.read(screen, 4096):
                    shown += part
            except OSError:
                pass                                                          # the process left its terminal
            os.close(screen)
            self.assertEqual(os.waitpid(pid, 0)[1], 0, shown.decode())
        else:
            subprocess.run(argv, executable=sys.executable, env=own, check=True, timeout=60, start_new_session=not terminal,
                           **({"stdin": given} if hasattr(given, "fileno") else {"input": given or b""}))
            for end in filter(None, (keeper, screen)):
                os.close(end)
        return json.loads(out.read_text(encoding="utf-8"))

    def window(self, harness, *texts, sid=None, words=(), end=True, **more):
        """A window in a terminal (OpenCode: with a server of its own) the person typed in, closed unless told not to."""
        sid = sid or self.sid(harness)
        got = self.process(harness, words, self.calls(harness, sid, texts), server=["--stdio"] if harness == "opencode" else None, **more)
        if end:
            st.record_session_end(harness, sid, "prompt_input_exit", "boot")
        return sid, got

    def said(self, harness, sid):
        return {row["text"]: row["said"] for row in titles.read_timeline(sid, harness=harness) if row["kind"] == "prompt"}

    def shown(self, text):
        """The words one input was given, without their times."""
        if HEAD not in text:
            return []
        block = text.split(HEAD + "\n", 1)[1].split("\n" + END, 1)[0].split("\n")[1:]
        for line in block:
            self.assertRegex(line, r"^- \(\d\d-\d\d \d\d:\d\d\) 「.*」$")
        return [line.split(") 「", 1)[1][:-1] for line in block]


class WindowProcessTest(Base):
    def test_a_new_window_starts_with_what_was_said_in_the_closed_ones_on_every_harness(self):
        self.window("claude", "마감은 수요일로 바뀌었어", "문틀은 손대지 마")
        self.window("opencode", "창고 문부터 해", words=["run", "--standalone", "창고 문부터 해"])
        self.window("codex", "파란 칠은 버렸어\n둘째 줄")
        words = ["마감은 수요일로 바뀌었어", "문틀은 손대지 마", "창고 문부터 해", "파란 칠은 버렸어 …"]
        for harness in st.HARNESSES:
            with self.subTest(harness=harness):
                _sid, (*_start, first, second) = self.window(harness, "이어서 해줘", "그다음 말", end=False)
                self.assertEqual(self.shown(first), words)
                self.assertNotIn(HEAD, second)

    def test_the_first_words_are_judged_by_the_process_they_came_through(self):
        brief, typed = "인계 글을 읽고 이어받으세요 /tmp/x/HANDOVER.md", "사람이 친 첫 말"
        agents = {"CLAUDE_CODE_SESSION_ID": "x", "CODEX_THREAD_ID": "y", "OPENCODE_SESSION_ID": "z"}
        once = {"claude": ["-p"], "codex": ["exec"], "opencode": ["run", "--standalone"]}
        self.window("claude", "앞 창의 말")
        (self.tmp / "note").write_text(typed, encoding="utf-8")
        note = open(self.tmp / "note", "rb")
        self.addCleanup(note.close)
        for harness, number in zip(st.HARNESSES, agents.items()):
            server = ["--stdio"] if harness == "opencode" else None
            carried = ["--prompt", brief] if harness == "opencode" else ["--model", "m", brief]
            for name, words, text, more, own in (
                    ("a window another session opened with it", carried, brief, {}, False),
                    ("typed in a window", ["--model", "m"], typed, {}, True),
                    ("a one-time run typed in a terminal", [*once[harness], typed], typed, {"given": b""}, True),
                    ("one that reads the text from a file", once[harness], typed, {"given": note}, True),
                    ("a one-time run from an agent's shell", [*once[harness], typed], typed,
                     {"given": b"", "env": dict([number])}, False),
                    ("a one-time run a program of the terminal starts", [*once[harness], typed], typed,
                     {"given": b"", "program": True}, False),
                    ("a one-time run without a terminal", [*once[harness], typed], typed, {"terminal": False}, False),
                    ("a window given the text through a pipe", ["--model", "m"], typed, {"given": typed.encode()}, False),
                    ("a window given the text from a file", ["--model", "m"], typed, {"given": note}, False)):
                with self.subTest(harness=harness, case=name):
                    sid = self.sid(harness)
                    got = self.process(harness, words, self.calls(harness, sid, [text]), server=server, **more)[-1]
                    self.assertEqual(self.said(harness, sid), {text: own})
                    self.assertEqual(bool(self.shown(got)), own)
            with self.subTest(harness=harness, case="no process to see"), \
                    mock.patch("pane_ownership._caller_runtime", return_value=(None, False)):
                sid = self.sid(harness)
                for call, more in self.calls(harness, sid, [typed, "둘째 말"]):
                    self.assertNotIn(HEAD, st.run_hook(*call, cwd=str(self.repo), startup_context={}, deferred=[], **more))
                self.assertEqual(self.said(harness, sid), {typed: False, "둘째 말": True})

    def test_every_word_given_to_runs_that_go_on_with_one_conversation_is_the_persons(self):
        sid, opened = self.sid("claude"), self.sid("opencode")
        for number, text in enumerate(("첫 마디", "둘째 마디", "셋째 마디")):
            self.process("claude", ["-p", text, *(["--resume", sid] if number else [])],
                         self.calls("claude", sid, [text], "resume" if number else "startup"), given=b"")
            self.process("opencode", ["run", "--standalone", *(["--session", opened] if number else []), text],
                         self.calls("opencode", opened, [text]), given=b"", server=["--stdio"])
        words = {"첫 마디": True, "둘째 마디": True, "셋째 마디": True}
        self.assertEqual((self.said("claude", sid), self.said("opencode", opened)), (words, words))
        self.process("opencode", ["run", "--standalone", "--session", opened, "에이전트가 시킨 말"], given=b"", server=["--stdio"],
                     calls=self.calls("opencode", opened, ["에이전트가 시킨 말"]), env={"CLAUDE_CODE_SESSION_ID": "x"})
        self.assertFalse(self.said("opencode", opened)["에이전트가 시킨 말"])

    def test_a_window_behind_a_shared_service_is_the_one_its_harness_names(self):
        import process_row
        import session_shell
        typed, brief = "창에서 친 말", "다른 세션이 실은 글"
        for harness, carried in (("codex", [brief]), ("opencode", ["--prompt", brief]), ("opencode", ["run", typed])):
            pid, screen = pty.fork()
            if not pid:
                os.execv(sys.executable, [harness, "-c", "import time; time.sleep(60)", *carried])
            self.addCleanup(os.close, screen)
            self.addCleanup(os.waitpid, pid, 0)
            self.addCleanup(os.kill, pid, 9)
            while (process_row.argv(pid) or [b""])[0] != harness.encode():
                pass                                                          # the child has not run its command yet
            window = session_shell.process(pid)
            named = None if "run" in carried else (pid, window["start"])
            own = (os.getpid(), os.getppid(), 0, 0, 0, "1")
            with self.subTest(harness=harness, carried=carried), mock.patch("pane_ownership._caller_runtime", return_value=(own, True)), \
                    mock.patch.object(session_shell, "_lifecycle_owner", return_value=(window, {})), \
                    mock.patch("opencode_tui_exit._live_owner", return_value=named), \
                    mock.patch.object(st, "_command_words", side_effect=lambda pid, real=st._command_words: (
                        ["opencode", "serve", "--service"] if pid == own[0] else real(pid))):
                for text, wrote in ((typed, True), (brief, None if "run" in carried else False)):
                    found = st._window_process(harness, "s", text, {})
                    self.assertEqual(found, None if wrote is None else pid)
                    self.assertIs(st._person_wrote(harness, found, text), wrote)
                    if harness == "opencode":                                    # no search with each later prompt
                        self.assertIsNone(st._window_process(harness, "s", text, {}, False))

    def test_the_harness_is_asked_once_about_one_prompt(self):
        import session_shell
        for answer in ((session_shell.process(os.getpid()), {}), None, OSError("no answer")):
            with self.subTest(answer=answer), mock.patch.object(session_shell, "_lifecycle_owner", side_effect=[answer]) as asked:
                for call, more in self.calls("codex", self.sid("codex"), ["첫 말"])[1:]:
                    st.run_hook(*call, cwd=str(self.repo), startup_context={}, deferred=[], env={}, **more)
                self.assertEqual(asked.call_count, 1)

    def test_a_conversation_kept_in_the_background_has_no_window(self):
        import pane_ownership
        window = {"pid": os.getpid(), "parent": 7, "start": "1"}
        for service, expected in ((False, os.getpid()), (True, None)):
            with mock.patch("session_shell._lifecycle_owner", return_value=(window, {})), mock.patch.object(
                    pane_ownership, "_caller_runtime", side_effect=lambda pid, harness: ((pid,), service and pid == 7)):
                self.assertEqual(st._window_process("claude", "s", "말", {}), expected)


class NewWindowTest(Base):
    """Which windows are given the words, and whose; the process's own answer is given here."""

    def setUp(self):
        super().setUp()
        self.wrote = True
        for patch in (mock.patch.object(st, "_window_process", return_value=None),
                      mock.patch.object(st, "_person_wrote", side_effect=lambda *_: self.wrote)):
            patch.start()
            self.addCleanup(patch.stop)

    def talk(self, harness, *texts, sid=None, source="startup", cwd=None, end=True, env=None, **more):
        sid, got = sid or self.sid(harness), []
        for call, given in self.calls(harness, sid, texts, source):
            got.append(st.run_hook(*call, cwd=str(cwd or self.repo), startup_context={}, deferred=[], env=env or {}, **given,
                                   **(more if call[1] == "prompt" else {})))
        if end:
            st.record_session_end(harness, sid, "prompt_input_exit", "boot")
        return sid, got[-1]

    def given(self, *args, **more):
        return self.shown(self.talk(*args, end=False, **more)[1])

    def test_a_window_that_is_not_opened_anew_by_the_person_is_given_nothing(self):
        for harness in st.HARNESSES:
            self.talk(harness, "앞 창의 말")
        everything = ["앞 창의 말"] * 3
        self.assertEqual(self.given("claude", "진행해"), everything)            # a bare go-ahead opens one too
        for text in ("/compact", "/hearting-claude:session-tidy", '<pasted_content id="a1">\n붙여 넣은 글\n</pasted_content id="a1">'):
            self.assertEqual(self.given("claude", text), everything)             # and so does a command, or a paste
        for harness in ("claude", "codex"):
            for source in ("resume", "fork", "clear", "compact", "select", ""):
                with self.subTest(harness=harness, source=source):
                    self.assertEqual(self.given(harness, "새 창의 말", source=source), [])
        notice = "<task-notification>\n<summary>끝난 일</summary>\n</task-notification>"
        ref = "0123456789abcdef" * 2
        unproved = (f"인계 카드입니다\n\n(peer-from: claude [62] ; ref={ref})", "끝난 일\n\n— [d4] 창고",
                    f"끝난 일\n\n(runtime-from: Hearting runtime ; ref={ref})", "[요청 rq-00aa11] [74] → [wB] │ 자리 인계",
                    f'<pasted_content id="a1">\n인계\n\n(peer-from: claude [62] ; ref={ref})\n</pasted_content id="a1">')
        for harness in st.HARNESSES:
            with self.subTest(harness=harness):
                for text in unproved:                                          # a mark no record proves
                    self.assertEqual(self.given(harness, text), [], text)
                self.assertEqual(self.given(harness, "일꾼의 글", env={"AGENT_SESSION_ROLE": "worker"}), [])
                self.assertEqual(self.given(harness, notice), [])
                self.assertEqual(self.given(harness, notice, "그다음 친 말"), [])
                for self.wrote in (False, None):                               # another session's window, or one not known
                    self.assertEqual(self.given(harness, "새 창의 말"), [])
                self.wrote = True
                card = st.session_seat(st.resolve_seat(harness, str(self.repo), env={}, sid=(sid := self.sid(harness))), harness, sid)
                with mock.patch.object(st, "confirmed_predecessor_identity", return_value={"harness": harness, "sid": self.sid(harness)}):
                    self.assertEqual(self.given(harness, "이어받은 창의 말", sid=card.sid or sid), [])
        self.assertEqual(self.given("opencode", "부모가 시킨 글", prompt_meta={"child": True}), [])
        rollout = self.tmp / "rollout.jsonl"
        for payload, words in (({"forked_from_id": "a"}, []), ({}, everything)):
            rollout.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n", encoding="utf-8")
            self.assertEqual(self.given("codex", "새 창의 말", transcript=str(rollout)), words)
        with sqlite3.connect(self.tmp / "opencode.db") as con:
            con.execute("CREATE TABLE session_v2 (id TEXT, fork_session_id TEXT)")
            con.executemany("INSERT INTO session_v2 VALUES (?, ?)", [("ses_forked", "ses_a"), ("ses_plain", None)])
        con.close()
        self.assertEqual(self.given("opencode", "새 창의 말", sid="ses_forked"), [])
        self.assertEqual(self.given("opencode", "새 창의 말", sid="ses_plain"), everything)

    def test_a_window_that_takes_over_a_card_is_given_the_card_alone(self):
        author, _ = self.talk("claude", "앞 창의 말")
        seat = st.session_seat(st.resolve_seat("claude", str(self.repo), env={}, sid=author), "claude", author)
        st.write_session_card(seat, "claude", author, "## 원래 목표\n- 창고 문을 고친다.\n", cwd=str(self.repo))
        sid = self.sid("claude")
        with mock.patch.object(st, "confirmed_predecessor_identity", side_effect=lambda _seat, _harness, asked: (
                {"harness": "claude", "sid": author} if asked == sid else None)):
            got = self.talk("claude", "이어받은 창의 말", sid=sid, end=False)[1]
        self.assertIn("창고 문을 고친다.", got)
        self.assertNotIn(HEAD, got)

    def test_only_the_persons_words_in_this_projects_closed_windows_are_given(self):
        import human_wait_state as state
        elsewhere, beside, unknown = (self.tmp / name for name in ("elsewhere", "beside", "unknown"))
        for folder in (elsewhere, beside, unknown):
            folder.mkdir()
        self.assertEqual(self.given("claude", "말이 없을 때"), [])
        ref = "0123456789abcdef" * 2
        sid, _ = self.talk("claude", "이 프로젝트의 말", f"다른 세션의 글\n\n(peer-from: claude [62] ; ref={ref})",
                           "<system-reminder>런타임 글</system-reminder>", end=False)
        seat = st.session_seat(st.resolve_seat("claude", str(self.repo), env={}, sid=sid), "claude", sid)
        self.assertIsNotNone(state.register_message("claude", sid, seat, "숨길 물음?", secret=True,
                                                    sequence=st.read_json(st._prompt_seq_path(seat))["seq"]))
        self.talk("claude", "보라빛 바다", sid=sid, source="resume")            # its answer
        self.talk("codex", "옆 폴더의 말", cwd=beside)
        self.talk("codex", "다른 프로젝트의 말", cwd=elsewhere)
        self.talk("codex", "모르는 폴더의 말", cwd=unknown)
        self.talk("codex", "닫혔는지 모르는 창의 말", end=False)
        self.talk("claude", "닫았다가 다시 연 창의 말", sid=(again := self.sid("claude")))
        st.run_hook("claude", "start", again, source="resume", cwd=str(self.repo), env={}, now=st.now_epoch() + 60, render_context=False)
        key = st.project_key_for(str(self.repo))
        now = st.now_epoch()
        st.atomic_write_json(st._project_key_cache(), {str(self.repo): {"key": key, "at": now}, str(beside): {"key": key, "at": now},
                                                       str(elsewhere): {"key": "another", "at": now}})
        for harness in st.HARNESSES:
            self.assertEqual(self.given(harness, "새 창의 말"), ["이 프로젝트의 말", "옆 폴더의 말"])

    def test_the_newest_words_come_first_whole_and_no_other_part_gives_way(self):
        said = []
        for window in range(4):
            texts = [f"지어낸 말 {window}-{number} " + "가" * 150 for number in range(3)]
            sid, _ = self.talk("claude", *texts)
            os.utime(titles.timeline_path(sid), (START + window,) * 2)
            said += texts
        whole = self.talk("claude", "새 창의 말", end=False)[1]
        words = self.shown(whole)
        block = whole[whole.index(HEAD):whole.index(END) + len(END)]
        self.assertEqual(words, said[-len(words):])
        self.assertTrue(1_500 - 180 < len(block) <= 1_500, len(block))
        fill = lambda _cwd, room: "실" * (room // 3)                             # a part that takes all the room it is given
        with mock.patch.object(st, "_lab_block", side_effect=fill):
            full = self.talk("claude", "새 창의 말", end=False)[1]
            with mock.patch.object(G, "prior_words", return_value=""):
                plain = self.talk("claude", "새 창의 말", end=False)[1]
        self.assertEqual(full, plain + "\n" + block)
        self.assertGreater(len(plain.encode()), st.INJECTION_MAX_BYTES - 10)

    def test_a_failure_leaves_the_first_input_as_it_was(self):
        self.talk("claude", "앞 창의 말")
        with mock.patch.object(st, "_lab_block", return_value="실험 이름"), \
                mock.patch.object(G, "prior_words", side_effect=RuntimeError):
            self.assertEqual(self.talk("claude", "새 창의 말", end=False)[1], "실험 이름")

    def test_the_words_around_them_are_in_both_languages(self):
        self.talk("claude", "앞 창의 말")
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            got = self.talk("claude", "새 창의 말", end=False)[1]
        self.assertRegex(got, re.compile(r"What the user said in this project's earlier windows, now closed \(verbatim\):\n"
                                         r"Keep to .* new task or an approval\.\n- \(.*\) 「앞 창의 말」\n\(end of the earlier windows' words\)"))


if __name__ == "__main__":
    unittest.main()
