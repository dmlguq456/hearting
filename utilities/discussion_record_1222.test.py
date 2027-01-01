"""12-22: a discussion with the person keeps one record while it goes on (`hearting run discuss`), and the work tab's DISCUSSION box
reads it back (the person: "실질적으로 사용자과 토론을 하는 라우팅도 그닥 없는듯", "방금 같은 경우를 하고 싶다 이거지").

1. the command opens, edits and ends one document, and every call says the one next step;
2. the person's words stand as said, apart from what the agent put forward; what a decision replaced is written too;
3. a broken record gives no box and no guess, and the command says what to do; other bytes of the file stay as they are;
4. a session sees its own record alone, in the three harnesses; a worker opens none;
5. the box in its four scenes (early, late, disputed, ended), each word from the record; no answer is taken; a press opens the record;
6. a direction check's box is drawn as before, alone or beside a discussion;
7. the offer stands once in the shared start text, the same in the three adapters.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import io
import json
import re
import shlex
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools"), str(ROOT / "utilities")]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
SESSIONS = {"claude": ("CLAUDE_CODE_SESSION_ID", "readme-claude-api"), "codex": ("CODEX_THREAD_ID", "readme-codex-api"),
            "opencode": ("OPENCODE_SESSION_ID", "readme-oc-ml")}
OPENING = "케언도 지금 좀 많이 허점이 생겼고. 방향을 좀 잃은 느낌이야."


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        patcher = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko", "XDG_STATE_HOME": str(self.base / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def environ(self, harness="claude", sid=None, env=None):
        name, default = SESSIONS[harness]
        return {**{key: value for key, value in os.environ.items() if key not in {n for n, _sid in SESSIONS.values()}},
                name: sid or default, **(env or {})}

    def run_discuss(self, *args, **who):
        """The command as a session's shell runs it."""
        return subprocess.run([sys.executable, "-B", str(ROOT / "utilities/discuss.py"), *args], cwd=self.project,
                              env=self.environ(**who), capture_output=True, text=True, timeout=120)

    def discuss(self, *args, code=0, **who):
        """The same command in this process (`main`): its lines, its exit code checked."""
        import discuss
        out, err, here = io.StringIO(), io.StringIO(), os.getcwd()
        with mock.patch.dict(os.environ, self.environ(**who), clear=True), redirect_stdout(out), redirect_stderr(err):
            os.chdir(self.project)
            try:
                done = discuss.main(list(args))
            except SystemExit as exc:
                done = exc.code if isinstance(exc.code, int) else 1
            finally:
                os.chdir(here)
        self.assertEqual(done, code, out.getvalue() + err.getvalue())
        return out.getvalue().splitlines()

    def record(self):
        found, = self.project.glob(".agent_reports/research/*/DISCUSSION.md")
        return found

    def text(self):
        return self.record().read_text(encoding="utf-8")

    def items(self):
        from fleet import discussion_record
        return discussion_record.load(str(self.record()))["items"]

    def talk(self, **kwargs):
        """케언의 방향, up to the third decision (the words are the person's own of 12-14 and 12-15)."""
        self.discuss("start", "케언의 방향", "--said", OPENING, **kwargs)
        self.discuss("add", "decided", "하팅이 케언을 조작", "--said", "하팅에서 케언을 제어하는 툴을 만드는게 나을것 같다는 느낌이야.",
                     "--proposed", "사용자 · 하팅 · 케언의 역할을 나눈 표", **kwargs)
        self.discuss("add", "open", "level 체계", "--said", "level 시스템이 오히려 좀 헷갈리나?", **kwargs)

    def later(self, **kwargs):
        self.discuss("add", "decided", "산출물이 케언의 중심", "--said", "오히려 메인이 되면 안되는건가?", **kwargs)
        self.discuss("add", "decided", "확인할 것은 맥북 로컬에서", "--said", "전부 즉각 로컬에서 읽을 수 있게 되어야해.", **kwargs)
        self.discuss("add", "open", "직접 고친 글", **kwargs)


class TheCommand(Case):
    def test_1_open_edit_and_end_each_with_one_next_step(self):
        none = self.discuss()
        self.assertEqual(none[0], "이 세션에 열린 논의가 없습니다")
        started = self.discuss("start", "케언의 방향", "--said", OPENING)
        self.assertEqual((started[0], len(started)), ("논의 기록을 열었습니다 · 정해진 것 0 · 이견 0 · 열린 것 0", 3))
        self.assertEqual(started[1], "기록: " + str(self.record()))
        self.assertIn('add decided|dissent|open|changed|basis', started[2])
        self.assertRegex(self.record().parent.name, r"\A\d{4}-\d\d-\d\d_케언의-방향\Z")
        opened = self.discuss("add", "open", "level 체계")
        self.assertEqual(opened[0], "열린 것에 적었습니다 · 정해진 것 0 · 이견 0 · 열린 것 1")
        self.assertIn('--replaces "level 체계"', opened[1])
        unsaid = self.discuss("add", "decided", "로컬 전환부터")
        self.assertIn("사용자의 말씀이 없습니다", unsaid[1])
        settled = self.discuss("add", "decided", "level은 뒤에 정함", "--said", "모르겠어", "--replaces", "level")
        self.assertEqual(settled[0], "정해진 것에 적었습니다 · 「level 체계」 대신 · 정해진 것 2 · 이견 0 · 열린 것 0")
        self.assertIn("hearting run discuss end", settled[1])
        ended = self.discuss("end", "--roadmap", "여섯 단계")
        self.assertEqual(ended[0], "논의를 끝냈습니다 · 정해진 것 2 · 이견 0 · 열린 것 0")
        self.assertEqual(self.items()["roadmap"], ["여섯 단계"])
        for lines in (none, started, opened, unsaid, settled, ended):
            self.assertEqual([line.startswith("다음: ") for line in lines], [False] * (len(lines) - 1) + [True], lines)
        self.assertRegex(self.text(), r"(?s)\A---\ndiscussion: ended\nsession: claude/readme-claude-api\nstarted: \S+\nended: \S+\n---\n# 케언의 방향\n")
        # Ended: nothing more goes in, a roadmap line aside; its own file goes on again.
        self.assertIn("끝났습니다", self.discuss("add", "open", "하나 더", code=1)[0])
        self.discuss("end", "--roadmap", "로컬 전환")
        self.assertEqual(self.items()["roadmap"], ["여섯 단계", "로컬 전환"])
        self.discuss("start", "--file", str(self.record()))
        self.discuss("add", "open", "하나 더")
        self.assertIn("discussion: open\n", self.text())
        self.assertNotIn("ended:", self.text())

    def test_1_a_new_project_that_begins_with_a_discussion_takes_registered_work(self):
        import artifact_producer
        state = lambda: artifact_producer.classify_root(self.project / ".agent_reports")["state"]
        self.assertEqual(state(), "inactive-empty")
        self.discuss("start", "첫 이야기", "--said", "무엇부터 할까?")
        self.assertEqual(state(), "active")
        self.assertIn("무엇부터 할까?", self.text())
        # An old folder stays as it is: a discussion opens nothing there.
        old = self.base / "old"
        (old / ".agent_reports/research/2025-01-01_note").mkdir(parents=True)
        (old / ".agent_reports/research/2025-01-01_note/report.md").write_text("옛 글\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(old)], check=True)
        self.project, before = old, artifact_producer.classify_root(old / ".agent_reports")["state"]
        self.discuss("start", "옛 폴더의 이야기", sid="another-session")
        self.assertEqual((before, artifact_producer.classify_root(old / ".agent_reports")["state"]), ("inactive-with-legacy",) * 2)

    def test_1_a_second_start_and_a_usage_error_write_nothing(self):
        self.talk()
        before = self.text()
        self.assertIn("이미 있습니다: 케언의 방향", self.discuss("start", "다른 것", code=1)[0])
        self.discuss("add", "nothing", "x", code=2)
        self.discuss("add", "open", "   ", code=2)
        self.discuss("start", code=2)
        self.assertIn("없어", self.discuss("add", "decided", "x", "--replaces", "없는 줄", code=1)[0])
        self.discuss("add", "open", "level 값")
        many = self.discuss("add", "decided", "x", "--replaces", "level", code=1)
        self.assertEqual(many[1:3], ["  level 체계", "  level 값"])
        self.assertEqual(self.text().replace("- **level 값**\n", ""), before)

    def test_1_lines_added_side_by_side_all_stand(self):
        self.discuss("start", "함께 적기")
        with ThreadPoolExecutor(6) as pool:
            done = list(pool.map(lambda n: self.run_discuss("add", "open", "줄 %d" % n), range(6)))
        self.assertEqual([one.returncode for one in done], [0] * 6, done)
        self.assertEqual(sorted(self.items()["open"]), ["줄 %d" % n for n in range(6)])

    def test_2_the_persons_words_apart_from_the_proposal(self):
        self.talk()
        self.assertIn('\n"%s"\n' % OPENING, self.text())
        self.assertIn('1. **하팅이 케언을 조작** "하팅에서 케언을 제어하는 툴을 만드는게 나을것 같다는 느낌이야." '
                      "제안: 사용자 · 하팅 · 케언의 역할을 나눈 표\n", self.text())
        self.assertIn("큰따옴표 안은 사용자의 말씀 그대로", self.text())

    def test_2_what_changed_and_why(self):
        self.discuss("start", "케언의 방향")
        self.discuss("add", "decided", "보드가 중심", "--said", "보드")
        self.discuss("add", "decided", "둘째", "--said", "응")
        self.discuss("add", "decided", "산출물이 중심", "--said", "꼭 칸반의 형태일 필요는 없어.", "--replaces", "보드가 중심")
        self.assertEqual(self.items()["decided"], ["둘째", "산출물이 중심"])
        self.assertIn('- **보드가 중심 → 산출물이 중심** "꼭 칸반의 형태일 필요는 없어."\n', self.text())
        self.assertRegex(self.text(), r"1\. \*\*둘째\*\*.*\n2\. \*\*산출물이 중심\*\*")
        # The same decision written again with the person's words is no change.
        self.discuss("add", "decided", "둘째", "--said", "그래", "--replaces", "둘째")
        self.assertEqual(self.items()["changed"], ["보드가 중심 → 산출물이 중심"])

    def test_2_a_settled_line_leaves_the_persons_words(self):
        self.discuss("start", "케언의 방향")
        self.discuss("add", "dissent", "보드를 둘지", "--said", "보드는 필요해.", "--proposed", "보드 없이 목록만")
        self.discuss("add", "open", "level 값")
        self.discuss("add", "decided", "보드는 목록으로", "--said", "그러자.", "--replaces", "보드를")
        self.discuss("add", "decided", "level은 뒤에", "--said", "응", "--replaces", "level 값")
        self.assertIn('1. **보드는 목록으로** "그러자."\n    - **보드를 둘지** "보드는 필요해." 제안: 보드 없이 목록만\n2. **level은 뒤에** "응"\n',
                      self.text(), "a line that held no more than itself leaves nothing under the new one")
        # A decision that changes: its words go under what changed; a later change carries them on, once each.
        self.discuss("add", "decided", "보드도 둔다", "--said", "역시 보드가 있어야겠어.", "--replaces", "보드는 목록으로")
        self.assertIn('- **보드는 목록으로 → 보드도 둔다** "역시 보드가 있어야겠어."\n    - **보드는 목록으로** "그러자."\n'
                      '      - **보드를 둘지** "보드는 필요해." 제안: 보드 없이 목록만\n', self.text())
        for said in ("보드는 필요해.", "그러자."):
            self.assertEqual(self.text().count('"%s"' % said), 1)
        self.assertEqual((self.items()["decided"], self.items()["dissent"], self.items()["open"]), (["level은 뒤에", "보드도 둔다"], [], []))
        self.assertEqual(self.items()["changed"], ["보드는 목록으로 → 보드도 둔다"])

    def test_1_what_is_left_for_later_is_one_backlog_command(self):
        listed = self.project / ".agent_reports/backlog.md"

        def later(title, **job):
            """The backlog command the end of a discussion ``title`` prints, with ``job`` (its state) already on the list."""
            if job:
                self.backlog("add", title, "--state", job["state"], "--campaign", "2026-12-01_v4")
            self.discuss("start", title, "--said", "it's 어디로 가지?")
            ended = self.discuss("end", "--roadmap", "여섯 단계", "--roadmap", "로컬 전환")
            return re.search(r"이으세요: hearting run backlog (.*) \(논의를", ended[-1])

        def run(found):
            self.backlog(*shlex.split(found[1]))
            text = listed.read_text(encoding="utf-8")
            self.assertNotIn("backlog", self.discuss()[-1], "its job names the record: nothing is left to do")
            return text
        text = run(found := later("케언의 방향"))
        self.assertTrue(found[1].startswith("add '케언의 방향' --source "), found[1])
        self.assertIn("source: it's 어디로 가지?", text)
        self.assertRegex(text, r"note: 토의 기록 research/\S+_케언의-방향/DISCUSSION.md · 여섯 단계 · 로컬 전환")
        self.assertEqual(text.count("\n- "), 1, "one job, however many roadmap lines")
        text = run(found := later("기다리던 토의", state="discuss"))
        self.assertTrue(found[1].startswith("state '기다리던 토의' ready --note "), found[1])
        self.assertNotIn("state: discuss", text)
        text = run(found := later("하던 일", state="ready"))
        self.assertTrue(found[1].startswith("note '하던 일' "), found[1])
        self.assertEqual((text.count("\n- "), text.count("DISCUSSION.md")), (3, 3))
        listed.write_text(text + "\n- 둘인 일\n  kind: task\n- 둘인 일\n  kind: task\n", encoding="utf-8")
        self.assertIsNone(later("둘인 일"))
        self.discuss("start", "남은 것만")
        self.discuss("add", "open", "level 체계")
        self.assertNotIn("backlog", self.discuss("end")[-1])

    def test_1_the_job_a_talk_came_from_is_ready_only_when_nothing_is_left(self):
        listed = self.project / ".agent_reports/backlog.md"
        record = lambda title: next(self.project.glob(".agent_reports/research/*_%s/DISCUSSION.md" % title.replace(" ", "-")))
        ends = lambda: (re.search(r"이으세요: hearting run backlog (.*) \(논의를", self.discuss("end", "--roadmap", "여섯 단계")[-1]) or [None, ""])[1]
        # Something disputed or open: the job takes the record's place, and goes on waiting.
        for kind in ("dissent", "open"):
            self.backlog("add", kind, "--state", "discuss", "--campaign", "2026-12-01_v4")
            self.discuss("start", kind)
            self.discuss("add", kind, "level 체계")
            self.assertTrue(ends().startswith("note %s " % kind))
        # A round that came to no conclusion, or left a dispute, is something left too.
        from fleet import discussion_record
        for title, facts, begins in (("못 끝낸 회차", {"result": "", "unsettled": "기한이 지남"}, "note"),
                                     ("이견 남은 회차", {"result": "목록으로", "dissent": "보드"}, "note"),
                                     ("끝난 회차", {"result": "목록으로"}, "state")):
            self.backlog("add", title, "--state", "discuss", "--campaign", "2026-12-01_v4")
            self.discuss("start", title)
            path = record(title)
            lines = ["- 때: 2026-12-23 03:11 ~ 03:20", "- 참여: [83] · [cf]"]
            lines += ["- %s: %s" % (discussion_record.ui_text("discuss.round." + what), value) for what, value in facts.items() if value]
            path.write_text(path.read_text(encoding="utf-8") + "\n## 1차 · rq-84996f\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
            self.assertEqual(discussion_record.load(path)["rounds"][-1]["result"], facts["result"])
            self.assertTrue(ends().startswith("%s '%s' " % (begins, title)), title)
        # A job that names the record is the one meant, whatever the talk is called: no second job under the talk's own title. It may name
        # a record it did not wait for, so it takes the roadmap and its state stays.
        self.backlog("add", "토의 라우팅", "--state", "discuss", "--campaign", "2026-12-01_v4")
        self.discuss("start", "백로그로 어떻게 이을까")
        self.backlog("note", "토의 라우팅", "써 봄: 기록 %s" % record("백로그로 어떻게 이을까").relative_to(self.project / ".agent_reports"))
        self.assertTrue((found := ends()).startswith("note '토의 라우팅' "), found)
        self.backlog(*shlex.split(found))
        self.assertNotIn("backlog", self.discuss()[-1], "written once")
        text = listed.read_text(encoding="utf-8")
        self.assertNotIn("\n- 백로그로 어떻게 이을까", text)
        self.assertRegex(text, r"- 토의 라우팅\n(?:  .*\n)*?  state: discuss\n")

    def backlog(self, *args):
        done = subprocess.run([sys.executable, "-B", str(ROOT / "utilities/backlog.py"), *args], cwd=self.project, env=self.environ(),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_3_a_full_record_takes_no_more_and_can_still_be_ended(self):
        from fleet import discussion_record
        self.discuss("start", "긴 논의")
        path = self.record()
        path.write_text(self.text() + "\n## 그림\n\n" + "가" * ((discussion_record.LIMIT - discussion_record.ROOM) // 3) + "\n", encoding="utf-8")
        before = self.text()
        full = self.discuss("add", "open", "하나 더", code=1)
        self.assertEqual((full[0], self.text()), ("기록이 가득 차서 아무것도 적지 않았습니다: %s" % path, before))
        self.assertIn("hearting run discuss end", full[1])
        self.discuss("end", "--roadmap", "로컬 전환")
        self.assertEqual(self.items()["roadmap"], ["로컬 전환"])

    def test_3_a_long_blank_in_a_heading_is_read_at_once(self):
        from fleet import discussion_record
        self.discuss("start", "빈칸")
        began = time.monotonic()
        discussion_record.parse(self.text() + "\n## 열린 것%sx\n" % (" " * 2000))
        self.assertLess(time.monotonic() - began, 1)
        self.assertEqual([part["kind"] for part in discussion_record.parse(self.text() + "\n## 열린 것 ##\n\n- a\n")["parts"]], ["open"])

    def test_3_a_file_edited_by_hand_keeps_its_other_words(self):
        self.talk()
        path = self.record()
        text = self.text().replace("## 정해진 것\n", "## 1. 정해진 것 (사용자 말씀)\n\n앞말.\n") + "\n## 그림\n\n- 그림의 줄\n"
        path.write_text(text, encoding="utf-8")
        self.assertEqual(self.items()["decided"], ["하팅이 케언을 조작"])
        self.discuss("add", "decided", "둘째", "--said", "응")
        self.discuss("add", "dissent", "보고 판을 따로 둘지")
        after = self.text()
        for kept in ("## 1. 정해진 것 (사용자 말씀)\n\n앞말.\n", "\n## 그림\n\n- 그림의 줄\n", '- **level 체계** "level 시스템이 오히려 좀 헷갈리나?"\n'):
            self.assertIn(kept, after)
        self.assertEqual(re.findall(r"^## (.*)$", after, re.M), ["1. 정해진 것 (사용자 말씀)", "이견", "열린 것", "그림"])

    def test_3_a_paragraph_written_among_the_lines_stays(self):
        self.talk()
        path = self.record()
        path.write_text(self.text().replace('헷갈리나?"\n', '헷갈리나?"\n  이어진 줄\n\n사람이 적은 문단.\n'), encoding="utf-8")
        self.discuss("add", "open", "둘째 줄")
        self.assertIn('헷갈리나?"\n  이어진 줄\n- **둘째 줄**\n\n사람이 적은 문단.\n', self.text())
        self.discuss("add", "decided", "level은 뒤에", "--said", "응", "--replaces", "level")
        self.assertIn("## 열린 것\n\n- **둘째 줄**\n\n사람이 적은 문단.\n", self.text())
        self.assertIn('. **level은 뒤에** "응"\n    - **level 체계** "level 시스템이 오히려 좀 헷갈리나?"\n      이어진 줄\n', self.text(),
                      "what belongs to the line goes with it, under what took its place")
        self.discuss("add", "decided", "둘째도 뒤에", "--said", "응", "--replaces", "둘째 줄")
        self.assertIn("## 열린 것\n\n사람이 적은 문단.\n", self.text())
        self.assertEqual((self.items()["open"], self.items()["decided"]), ([], ["하팅이 케언을 조작", "level은 뒤에", "둘째도 뒤에"]))

    def test_3_a_broken_record(self):
        from fleet import discussion_record
        self.talk()
        path = self.record()
        good = path.read_bytes()
        for name, raw in (("no front matter", b"# x\n"), ("no session", b"---\ndiscussion: open\n---\n# x\n"),
                          ("not text", b"---\n\xff\xfe\n---\n"), ("empty", b"")):
            path.write_bytes(raw)
            self.assertIsNone(discussion_record.box("claude", SESSIONS["claude"][1], time.time())[0], name)
            for args in ((), ("add", "open", "x"), ("end",)):
                said = self.discuss(*args, code=1)
                self.assertIn("기록을 읽지 못했습니다", said[0], name)
                self.assertTrue(said[-1].startswith("다음: "), name)
            self.assertEqual(path.read_bytes(), raw, "a broken record is not written over: " + name)
        path.unlink()
        os.mkfifo(path)
        self.assertIsNone(discussion_record.box("claude", SESSIONS["claude"][1], time.time())[0], "a FIFO is not waited on")
        path.unlink()
        self.assertIsNone(discussion_record.box("claude", SESSIONS["claude"][1], time.time())[0], "gone")
        # A new one may begin beside a broken one, and one put right goes on.
        path.write_bytes(b"broken")
        self.discuss("start", "케언의 방향")
        self.assertEqual(path.read_bytes(), b"broken")
        path.write_bytes(good)
        self.assertEqual(len(list(self.project.glob(".agent_reports/research/*/DISCUSSION.md"))), 2)

    def test_4_a_record_is_its_own_sessions(self):
        from fleet import discussion_record
        self.talk()
        box = lambda harness, sid: discussion_record.box(harness, sid, time.time())[0]  # noqa: E731
        self.assertIsNone(box("claude", "another-session"))
        self.assertIsNone(box("codex", SESSIONS["claude"][1]), "the same id in another harness")
        elsewhere = self.discuss(sid="another-session")
        self.assertEqual(elsewhere[1], "이 프로젝트의 열린 기록: " + str(self.record()))
        self.discuss("add", "open", "섞임", sid="another-session", code=1)
        self.assertNotIn("섞임", self.text())
        self.discuss("start", "다른 논의", sid="another-session")
        self.assertEqual((box("claude", "another-session")["title"], box("claude", SESSIONS["claude"][1])["title"]),
                         ("다른 논의", "케언의 방향"))
        # Taken over on purpose: it is the new session's, and no longer the old one's.
        first = next(path for path in self.project.glob(".agent_reports/research/*케언*/DISCUSSION.md"))
        self.discuss("start", "--file", str(first.parent), sid="third-session")
        self.assertEqual(box("claude", "third-session")["title"], "케언의 방향")
        self.assertIsNone(box("claude", SESSIONS["claude"][1]))
        self.assertEqual(self.discuss()[0], "이 세션에 열린 논의가 없습니다")

    def test_4_no_worker_and_no_plain_shell(self):
        worker = self.run_discuss("start", "x", env={"AGENT_DISPATCH_CHILD": "1"})
        self.assertEqual((worker.returncode, worker.stdout), (1, ""))
        self.assertIn("작업자", worker.stderr)
        plain = self.run_discuss("start", "x", env={SESSIONS["claude"][0]: ""})
        self.assertEqual(plain.returncode, 1)
        self.assertFalse((self.project / ".agent_reports/research").exists())

    def test_1_the_words_follow_the_persons_language(self):
        english = {"FLEET_NOW_LANG": "en"}
        self.assertEqual(self.discuss("start", "Direction", env=english)[0], "discussion record opened · decided 0 · disputed 0 · open 0")
        self.discuss("add", "decided", "Results first", "--said", "yes", env=english)
        self.discuss("add", "정해진 것", "둘째", "--said", "응")          # a part is found by its name in either language
        self.assertEqual(re.findall(r"^## (.*)$", self.text(), re.M), ["Decided"])
        self.assertEqual(self.items()["decided"], ["Results first", "둘째"])


SCRIPT = r"""
const pv=require(process.argv.at(-1));
const cases=JSON.parse(require('fs').readFileSync(0,'utf8'));
process.stdout.write(JSON.stringify(cases.map(c=>{
  const v=pv.render({width:c.width,height:c.height??46,side:c.side??true,fill:true,harness:c.harness??'claude',model:c.model,state:'idle',frame:1,
    brief:c.summary?()=>c.summary:undefined,background:c.background??'dark',configuration:{theme:c.theme??'terminal',rule_motion:'off'},folded:false,tab:c.tab??'work'});
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),parts:v.rows,actions:(v.hits||[]).map(h=>[h.row,h.action])};
})));
"""


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(list(cases), ensure_ascii=False),
                          capture_output=True, text=True, timeout=300)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def drawn_box(view):
    """The DISCUSSION box's rows without its frame: its top line's words, then each line."""
    rows = view["rows"]
    top = next((i for i, row in enumerate(rows) if "╭" in row and "DISCUSSION" in row), None)
    if top is None:
        return None
    end = next(i for i in range(top, len(rows)) if "╰" in rows[i])
    return [" ".join(re.sub(r"[│╭╮─]+", " ", rows[top]).split()), *(row.strip("│ ").rstrip() for row in rows[top + 1:end])]


class TheBox(Case):
    """Through the backend's own projection (`panel_projection` over the README demo world) and the panel's own drawing."""

    @classmethod
    def setUpClass(cls):
        from tools.fleet.tests import readme_demo, readme_panel
        cls.panel_rig = readme_panel
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            cls.world = readme_panel.World(readme_demo.snapshot()[0], time.time())

    def model(self, harness="claude", columns=40, at=None):
        self.world.now = time.time() if at is None else at
        return self.panel_rig.projection(self.world, harness, SESSIONS[harness][1], columns=columns, side=True)["panel"]

    def boxed(self, harness="claude", width=54, **kwargs):
        view, = render({"width": width, "harness": harness, "model": self.model(harness, width, **kwargs)})
        return drawn_box(view)

    def test_5_the_four_scenes(self):
        self.assertIsNone(self.boxed(), "no discussion, no box")
        self.talk()
        self.assertEqual(self.boxed(), ["1 DISCUSSION", "⇄ 케언의 방향", "정해진 것 1: 하팅이 케언을 조작", "열린 것 1: level 체계"])
        self.later()
        self.assertEqual(self.boxed(), ["1 DISCUSSION", "⇄ 케언의 방향", "정해진 것 3: 확인할 것은 맥북 로컬에서",
                                        "열린 것 2: level 체계 · 직접 고친 글"])
        self.discuss("add", "dissent", "보고 판을 따로 둘지")
        self.assertEqual(self.boxed()[3], "이견 1 · 보고 판을 따로 둘지")
        self.discuss("add", "changed", "이견을 거둠", "--replaces", "보고 판")
        for line in ("level 체계", "직접 고친 글"):
            self.discuss("add", "decided", line + "는 로드맵에서", "--said", "응", "--replaces", line)
        self.discuss("end", "--roadmap", "여섯 단계", "--roadmap", "로컬 전환부터")
        self.assertEqual(self.boxed(), ["1 DISCUSSION 끝", "✓ 케언의 방향", "정해진 것 5: 직접 고친 글는 로드맵에서",
                                        "로드맵: 여섯 단계 · 로컬 전환부터"])
        # It stays as long as a passed route result does.
        self.assertIsNotNone(self.boxed(at=time.time() + 3500))
        self.assertIsNone(self.boxed(at=time.time() + 3700))

    def test_5_only_what_the_record_holds(self):
        self.discuss("start", "케언의 방향")
        self.assertEqual(self.boxed(), ["1 DISCUSSION", "⇄ 케언의 방향"], "nothing settled yet: the title alone")
        self.discuss("add", "basis", "`a.md` 규칙")
        self.assertEqual(len(self.boxed()), 2)
        self.discuss("end")
        self.assertEqual(self.boxed(), ["1 DISCUSSION 끝", "✓ 케언의 방향"], "no roadmap written, no roadmap line")

    def test_5_the_three_harnesses_the_tab_count_and_the_press(self):
        for harness, (_name, sid) in SESSIONS.items():
            with self.subTest(harness=harness):
                before = self.model(harness)
                self.talk(harness=harness)
                model = self.model(harness)
                self.assertEqual(model["directions_open"], before["directions_open"] + 1)
                view, plain = render({"width": 54, "harness": harness, "model": model}, {"width": 54, "harness": harness, "model": before})
                self.assertEqual(drawn_box(view)[1:], ["⇄ 케언의 방향", "정해진 것 1: 하팅이 케언을 조작", "열린 것 1: level 체계"])
                self.assertIn("⇄1", next(row for row in view["rows"] if "소통" in row))
                self.assertNotIn("⇄1", next(row for row in plain["rows"] if "소통" in row).split("소통")[0])
                top = next(i for i, row in enumerate(view["rows"]) if "DISCUSSION" in row)
                self.assertEqual({action for row, action in view["actions"] if top <= row <= top + 4}, {"popup:DISCUSSION"})
                read = self.panel_rig.popup_read(self.world, sid, "discussion", columns=70)
                words = ["".join(run[0] for run in row) for row in read["rows"]]
                record = next(path for path in self.project.glob(".agent_reports/research/*/DISCUSSION.md")
                              if harness + "/" + sid in path.read_text(encoding="utf-8"))
                self.assertEqual("".join(words[:words.index("")]), str(record))
                self.assertIn("level 시스템이 오히려 좀 헷갈리나?", " ".join(words))
                self.assertNotIn("session:", " ".join(words))
                self.assertLessEqual(max(sum(run[2] for run in row) for row in read["rows"]), 70)

    def test_5_the_popup_and_the_watch(self):
        import session_shell
        binding = {"harness": "claude", "sid": SESSIONS["claude"][1], "native_pid": 1, "native_start": 1}
        request = {"kind": "discussion", "columns": 60, "open": "", "page": False, "rows": 30}
        self.assertEqual(session_shell._panel_popup(binding, request), {"ok": False, "reason": "no-discussion"})
        from fleet import discussion_record
        watched = discussion_record.box("claude", SESSIONS["claude"][1], time.time())[1]
        self.assertEqual(len(watched), 1, "where this session's pointer would come")
        self.talk()
        entry, watched = discussion_record.box("claude", SESSIONS["claude"][1], time.time())
        self.assertEqual(watched[1], str(self.record()))
        self.discuss("add", "basis", "`a.md` 규칙")       # not in the box: its stamp still tells a standing popup
        self.assertNotEqual(discussion_record.box("claude", SESSIONS["claude"][1], time.time())[0]["stamp"], entry["stamp"])
        with open(self.record(), "a", encoding="utf-8") as out:
            out.write("\n## 긴 글\n\n" + "긴 줄입니다 여러 번. " * 2500)
        answer = session_shell._panel_popup(binding, request)
        self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False).encode()), session_shell.POPUP_ANSWER_BYTES)
        self.assertEqual(answer["rows"][-1][0][0], "…")

    def test_5_short_of_cells_and_rows(self):
        self.talk()
        self.later()
        self.discuss("add", "dissent", "보고 판을 따로 둘지")
        model = self.model()
        for width in (32, 40, 54, 80):
            for height in range(12, 47, 2):
                view, = render({"width": width, "height": height, "model": model})
                self.assertEqual(len(view["rows"]), height, (width, height))
                self.assertEqual(len({sum(2 if ord(c) > 0x2e7f else 1 for c in row) for row in view["rows"]}), 1, (width, height))
        bottom, = render({"width": 120, "height": 10, "side": False, "model": model})
        self.assertFalse(any("DISCUSSION" in row for row in bottom["rows"]), "the bottom layout keeps its lines")

    def test_6_a_direction_check_is_drawn_as_before(self):
        check = {"id": "rt-frame0000000001", "kind": "direction", "done": False, "mark": "⇄", "title": "케언 접속 방식 정하기", "note": "",
                 "need": "답 필요", "meta": {"text": "frame · 물을 것 2", "elapsed": "12m"},
                 "ask": {"label": "답 필요:", "text": "어느 방식을 기본으로 할까요?"}, "lines": []}
        ended = {**check, "id": "rt-frame0000000002", "done": True, "mark": "✓", "title": "끝난 확인", "note": "끝",
                 "lines": [{"field": "result", "label": "결론:", "text": "사설 접속"}, {"field": "decided", "label": "정한 것 2", "text": "대신 정함"},
                           {"field": "remaining", "label": "남은 쟁점:", "text": "휴대폰"}]}
        summary = {"count": 1, "label": "QUESTIONS", "answerable": True,
                   "waits": [{"word": "답 대기", "line": [{"text": "어느 방식?"}], "answerable": True, "open": "q1", "route": check["id"]}]}
        base = {**self.model(), "routes": [], "route_count": 0, "route_total": 0, "route_label": ""}
        alone = {**base, "directions": [check, ended], "directions_open": 1}
        from fleet import discussion_record
        self.talk()
        talk = discussion_record.box("claude", SESSIONS["claude"][1], time.time())[0]
        beside = {**alone, "directions": discussion_record.with_talk([check, ended], talk), "directions_open": 2}
        self.assertEqual([d["title"] for d in beside["directions"]], ["케언 접속 방식 정하기", "케언의 방향", "끝난 확인"])
        self.assertEqual(discussion_record.with_talk([check, ended], None), [check, ended])
        one, both = render(*({"width": 54, "height": 60, "model": m, "summary": summary} for m in (alone, beside)))
        rows = lambda view, head, n: view["rows"][next(i for i, r in enumerate(view["rows"]) if head in r):][:n]  # noqa: E731
        self.assertEqual(drawn_box(one)[0], "2 DISCUSSION 답 필요")
        self.assertEqual(rows(one, "케언 접속 방식 정하기", 3), rows(both, "케언 접속 방식 정하기", 3))
        self.assertIn("◑ 답 필요: 어느 방식?", rows(one, "케언 접속 방식 정하기", 3)[2])
        self.assertEqual(rows(one, "끝난 확인", 4), rows(both, "끝난 확인", 4))
        pressed = lambda view, head: next(a for r, a in view["actions"] if head in view["rows"][r])  # noqa: E731
        self.assertEqual((pressed(both, "케언 접속"), pressed(both, "케언의 방향"), pressed(both, "끝난 확인")),
                         ("question:q1", "popup:DISCUSSION", pressed(one, "끝난 확인")))


HOST_SCRIPT = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),pv=require(process.argv[2]);
const src=fs.readFileSync(process.argv[1],'utf8'),cut=(a,b)=>{const at=src.indexOf(a);assert(at>=0,a);return src.slice(at,src.indexOf(b,at));};
const asked=[],answers=JSON.parse(process.argv[3]);
const c={panelModel:{},panelView:pv,cellWidth:undefined,cols:120,rows:40,epoch:0,empty:false,actionLines:[],table:null,settings:null,selection:1,expanded:true,
  block:{focused:false,leave(){}},statusPopup:null,statusGeneration:0,HELD_READ_AGE:60,height:()=>0,setImmediate,Date,process,
  resetTableInput(){},heldStop(){},rankedRoutes:()=>[],routeFirst:()=>null,queueDisplay(){},blockAction(){},followOpen(){},askFleet(){},askDoc(){},
  tableParts:r=>r.rows,readAction:async (request,op)=>{asked.push([op,request.kind,request.columns]);return answers[asked.length-1];}};
vm.createContext(c);
vm.runInContext('let tableAsking=false,tableAgain=false,boardMeasure=null;'+cut('const SECTIONS=','const headed=')+cut('const headed=','\n')
  +'\nfunction tableKind(k){return k==="ROUTE"?"route":"table";}\n'+cut('function askTable(){','// What the status popup has read')
  +cut('function openPopup(','// What a routes popup shows')+cut('let popupKeys={};','async function projection()')
  +'function press(action){'+cut("  if(action.startsWith('popup:')&&!settings){",'  queueDisplay();\n}')+'}'
  +'Object.assign(this,{press,refreshPopups,at:()=>table});',c);
(async()=>{
  const panel=stamp=>({directions:[{kind:'talk',path:'/r/DISCUSSION.md',stamp}]}),settle=()=>new Promise(done=>setImmediate(done));
  c.refreshPopups(panel('1'));
  c.press('popup:DISCUSSION');await settle();
  assert.equal(c.at().kind,'DISCUSSION');
  assert.deepEqual(asked,[['popup','discussion',pv.popupWidth(120,'table')-4]]);
  assert.deepEqual(c.at().rows,answers[0].rows);
  c.refreshPopups(panel('1'));await settle();assert.equal(asked.length,1,'an unchanged record is not read again');
  c.refreshPopups(panel('2'));await settle();assert.equal(asked.length,2);
  assert.deepEqual(c.at().rows,answers[1].rows,'a changed one is');
  console.log('ok');
})();
"""


class ThePress(unittest.TestCase):
    def test_5_a_press_reads_the_record_and_a_change_reads_it_again(self):
        answers = [{"ok": True, "kind": "discussion", "rows": [[{"text": "하나"}]], "hits": []},
                   {"ok": True, "kind": "discussion", "rows": [[{"text": "둘"}]], "hits": []}]
        done = subprocess.run(["node", "-e", HOST_SCRIPT, str(ROOT / "utilities/session-shell/host.cjs"), str(RENDERER), json.dumps(answers)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, "ok\n"), done.stderr)


class TheOffer(unittest.TestCase):
    def test_7_the_same_short_offer_in_the_three_adapters(self):
        body = (ROOT / "core/fragments/bootstrap-body.md").read_text(encoding="utf-8")
        offer, = [part for part in re.split(r"\n\n|\n(?=\d+\. )", body) if "hearting run discuss start" in part]
        self.assertIn("once", offer)
        self.assertLess(len(offer.encode()), 420)
        for target in ("adapters/claude/CLAUDE.md", "adapters/codex/AGENTS.md", "adapters/opencode/AGENTS.md"):
            self.assertEqual((ROOT / target).read_text(encoding="utf-8").count(offer), 1, target)
        self.assertIn("hearting run discuss", (ROOT / "core/WORKFLOW.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
