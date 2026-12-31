"""A job the person's words started is closed when it is seen working where they met it, not when it is installed (12-23, the
person: "내가 같은 문제를 계속 말하는게 지치니까 그것도 해결이 필요하겠다"; artifact-path-contract U11a; first written 12-16).

Through the shipped command (`hearting run backlog`): `close` keeps such a job eight days as `installed:`, apart from what is
left, and shows the person's words; `close --seen` closes it at once; the next write after eight days moves it; said again, it
opens with what was done then. A session's own memo is never the person's words, and any other job closes as before.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import json
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import backlog  # noqa: E402
import backlog_items as B  # noqa: E402

SHELL = ROOT / "utilities" / "session-shell"
FIRST, SECOND = ("rt-" + letter * 16 for letter in "ab")
# Three jobs of the closed record the person had to speak of again (the report of 12-23, §6): title, its words, what was written when it
# was closed as installed, the words said again, and the title the second job got.
CASES = {
    "1076": ("세션이 직접 띄운 쉘 · 백그라운드 명령도 패널에 보이게", "사용자 원문 11-30 「왜 패널에 안보이는거지?」", "v4.102.0 설치. 세 하네스에서 저절로 보임",
             "사용자 12-10 「하팅 패널엔 안잡히네?」", "큰 기록의 세션은 패널 SHELL 상자에 도는 셸이 안 뜸"),
    "1903": ("모델을 바꾼 세션의 패널 MODEL 줄이 옛 모델로 남음", "다른 감독이 옮긴 사용자 말씀: 「패널 표시 문제를 하팅에 알려」", "재발 보고 없음 — 다시 보이면 되살림",
             "사용자 12-14 「모델명도 반영이 안되고..」", "Codex 패널 MODEL이 옛 모델, SHELL에 끝난 명령이 running"),
    "3857": ("세션 간 토론이 도움말·시작 글에 없음", "현장 보고 — 사용자 「claude랑 토론을 한번 해봐」를 잘못 보냄", "v4.121.1 설치. 도움말에 드러냄",
             "사용자 12-22 「토론을 하는 기능을 이럴땐 써야할것 같은데..」", "세션 토론을 언제 쓰는지 세션이 모름"),
}
TITLE, SAID, DONE, AGAIN, SECOND_TITLE = CASES["1903"]


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="blg-seen-")
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / "project"
        self.root = self.project / ".agent_reports"
        (self.root / ".runtime" / "routes").mkdir(parents=True)
        self.file, self.closed = self.root / "backlog.md", self.root / "backlog-closed.md"
        for route in (FIRST, SECOND):
            (self.root / ".runtime" / "routes" / f"{route}.json").write_text(json.dumps({"route_id": route}))

    def backlog(self, *args, ok=True, lang="en"):
        env = dict(os.environ, AGENT_HOME=str(ROOT), FLEET_NOW_LANG=lang)
        env.pop("AGENT_ARTIFACT_ROOT", None)
        done = subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", *args], cwd=self.project,
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        return done.stdout if ok else done.stderr

    def text(self, path=None):
        return (path or self.file).read_text(encoding="utf-8")

    def counts(self):
        return B.counts(B.parse(self.text().splitlines()))

    def job(self, title=TITLE):
        return next(job for _heading, job in B.jobs(B.parse(self.text().splitlines())) if job["title"] == title)

    def installed_days_ago(self, days):
        day = datetime.date.today() - datetime.timedelta(days=days)
        self.file.write_text(re.sub(r"(?m)^  installed: \S+", f"  installed: {day}", self.text()), encoding="utf-8")


class SeenTest(Case):
    def test_1_a_job_the_person_spoke_of_stays_when_it_is_closed_and_shows_their_words(self):
        for name, (title, said, done, _again, _second) in CASES.items():
            with self.subTest(name):
                self.backlog("add", title, "--campaign", "c1", "--topic", name, "--source", said, "--verify", "그 창에서 보임")
                out = self.backlog("close", title, "--text", done)
                self.assertIn("stays in", out)
                self.assertIn(f"\nThe person said: {said}\nDone means: 그 창에서 보임\n", out)
                self.assertIn(f"hearting run backlog close {shlex.quote(title)} --seen ", out.splitlines()[-1])
                self.assertIn(f"- {title}\n  installed: {datetime.date.today()} {done}\n", self.text())
        self.assertFalse(self.closed.exists())
        before = self.text()
        self.assertIn("nothing written", self.backlog("close", TITLE, "--text", DONE))      # (the same command twice)
        self.assertEqual(self.text(), before)
        self.assertEqual((self.counts()["total"], self.counts()["topics"], self.counts()["installed"]), (0, 0, 3))

    def test_2_what_was_seen_closes_it_at_once(self):
        self.backlog("add", TITLE, "--source", SAID)
        self.assertIn("Closed", self.backlog("close", TITLE, "--text", DONE, "--seen", "Codex 창에서 바꾸니 새 이름"))
        self.assertIn(f"  closed: {datetime.date.today()} {DONE} · seen: Codex 창에서 바꾸니 새 이름\n", self.text(self.closed))
        self.backlog("add", SECOND_TITLE, "--source", SAID)
        self.backlog("close", SECOND_TITLE, "--text", DONE)
        self.assertIn("Closed", self.backlog("close", SECOND_TITLE, "--seen", "같은 창에서 봄"))
        self.assertIn(f"  installed: {datetime.date.today()} {DONE}\n", self.text(self.closed))
        self.assertEqual(B.jobs(B.parse(self.text().splitlines())), [])

    def test_3_eight_days_later_the_next_write_moves_it(self):
        self.backlog("add", TITLE, "--campaign", "c1", "--topic", "t", "--source", SAID)
        self.backlog("close", TITLE, "--text", DONE)
        self.installed_days_ago(7)
        self.backlog("add", "Another", "--source", "a review")
        self.assertEqual(self.job()["state"], "installed")
        self.installed_days_ago(8)
        self.assertIn("1 topics · 2 items.", self.backlog("add", "One more", "--topic", "u", "--source", "a review"))
        self.assertNotIn(TITLE, self.text())
        self.assertIn(f"## c1\n\n### t\n\n- {TITLE}\n", self.text(self.closed))
        self.assertIn(f"  closed: {datetime.date.today()} not said again in 8 days\n", self.text(self.closed))
        # The same title again, closed again: the record holds both, and any write (here a note, in Korean) moves the late ones.
        self.backlog("add", TITLE, "--source", SAID)
        self.backlog("close", TITLE)
        self.installed_days_ago(30)
        self.backlog("note", "Another", "본 것", lang="ko")
        self.assertIn(f"  closed: {datetime.date.today()} 8일 동안 다시 말씀 없음\n", self.text(self.closed))
        self.assertEqual(self.text(self.closed).count(f"- {TITLE}\n"), 2)

    def test_3_a_closed_file_that_cannot_take_it_holds_no_other_write_back(self):
        self.backlog("add", TITLE, "--source", SAID)
        self.backlog("close", TITLE)
        self.installed_days_ago(9)
        self.closed.mkdir()
        self.assertIn("Added", self.backlog("add", "While it is a folder", "--source", "a review"))
        self.closed.rmdir()
        self.closed.write_text("## c\n- Old\n```\nnever closed\n", encoding="utf-8")
        self.assertIn("Added", self.backlog("add", "While it is fenced", "--source", "a review"))
        self.assertEqual((self.job()["state"], self.counts()["total"]), ("installed", 2))

    def test_4_said_again_it_opens_with_what_was_done_then(self):
        for name, (title, said, done, again, second) in CASES.items():
            with self.subTest(name):
                self.backlog("add", title, "--campaign", "c1", "--topic", name, "--state", "ready", "--source", said)
                self.backlog("close", title, "--text", done)
                self.installed_days_ago(8)      # (its last day: what `add` shows is not moved from under the answer)
                out = self.backlog("add", second, "--topic", name, "--source", again)
                self.assertIn(f'\n  - "{title}": installed {datetime.date.today() - datetime.timedelta(days=8)}: {done}\n', out)
                self.assertIn(f"--correction && hearting run backlog close {shlex.quote(second)} --seen ", out)
                out = self.backlog("note", title, again, "--correction")
                self.assertRegex(out, rf'Opened "{re.escape(title)}" again .* Done before: installed \S+: {re.escape(done)}\.')
                self.assertEqual((self.job(title)["state"], self.job(title)["said"]), ("ready", again))
                self.assertRegex(self.text(), rf"\n  note: installed \S+ {re.escape(done)}\n  correction: {re.escape(again)} · at \S+Z\n")
                self.backlog("close", second, "--seen", "the same as " + title)
                self.backlog("close", title, "--seen", "그 창에서 봄")

    def test_5_the_same_title_said_again_opens_that_job(self):
        self.backlog("add", TITLE, "--campaign", "c1", "--source", SAID)
        self.backlog("close", TITLE, "--text", DONE)
        out = self.backlog("add", TITLE, "--campaign", "c2", "--topic", "다른 주제", "--source", AGAIN)
        self.assertIn("no second job added", out)
        self.assertIn(DONE, out)
        self.assertEqual((self.text().count(f"- {TITLE}"), self.counts()["total"], self.job()["said"]), (1, 1, AGAIN))
        # A session that sees it fail before the person does opens it by its state: no words are put in the person's mouth.
        self.backlog("close", TITLE, "--text", "다시 고침")
        self.backlog("state", TITLE, "ready", "--note", "이 창에서 아직 옛 이름")
        self.assertEqual((self.job()["state"], self.text().count("correction:")), ("ready", 1))
        self.assertIn(": installed " + str(datetime.date.today()) + " 다시 고침\n", self.text())

    def test_5_the_command_a_notice_offers_loses_nothing_of_what_was_done(self):
        for text in ("수 세는 곳을 고쳐 v5 설치", None):       # (closed with its text first, or only ever as the notice says it)
            with self.subTest(text):
                self.backlog("add", TITLE, "--campaign", "c1", "--source", SAID, "--note", "처음 본 증상")
                self.backlog("note", TITLE, "PR #12 병합 대기")
                with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
                    line, = backlog.close_notices({"#12": "PR #12"}, root=self.root)
                offered = shlex.split(line.split("close: ", 1)[1])[3:]
                if text:
                    self.backlog("close", TITLE, "--text", text)
                self.backlog(*offered)
                self.installed_days_ago(3)
                before = self.text()
                out = self.backlog(*offered)
                self.assertIn("nothing written", out)
                self.assertIn(f"\nThe person said: {SAID}\n", out)
                self.assertEqual(self.text(), before, "neither the text nor the day it was installed")
                done = f"installed {datetime.date.today() - datetime.timedelta(days=3)}: {text or 'PR #12 병합 대기'}"
                self.assertIn(f'\n  - "{TITLE}": {done}\n', self.backlog("add", SECOND_TITLE, "--source", AGAIN))
                self.assertIn(f"Done before: {done}.", self.backlog("note", TITLE, AGAIN, "--correction"))
                self.backlog("close", SECOND_TITLE, "--seen", "the same")
                self.backlog("close", TITLE, "--seen", "그 창에서 봄")

    def test_5_new_work_opens_the_job_it_takes_on(self):
        self.backlog("add", TITLE, "--source", SAID, "--route", FIRST)
        self.backlog("close", TITLE, "--text", DONE)
        self.installed_days_ago(30)
        self.assertIn(f": {DONE}.", self.backlog("link", TITLE, SECOND))
        self.assertEqual((self.counts()["total"], self.counts()["installed"], self.job()["installed"]), (1, 0, None))
        self.assertRegex(self.text(), rf"\n  note: installed \S+ {re.escape(DONE)}\n  route: {SECOND} · linked \S+Z\n")
        self.backlog("add", "Another", "--source", "a review")
        self.assertFalse(self.closed.exists(), "the days of the earlier install do not close it while the work runs")

    def test_5_a_write_does_not_move_the_job_it_touches(self):
        for title in (TITLE, SECOND_TITLE):
            self.backlog("add", title, "--source", SAID)
            self.backlog("close", title, "--text", DONE)
        self.installed_days_ago(8)
        self.assertIn("Added a note to", self.backlog("note", TITLE, "아직 못 봄"))
        self.assertEqual(self.job()["state"], "installed")
        self.assertIn("  note: 아직 못 봄\n", self.text())
        self.assertNotIn(SECOND_TITLE, self.text())                              # (the other late one goes, as before)
        self.backlog("add", "Another", "--source", "a review")
        self.assertIn("  note: 아직 못 봄\n", self.text(self.closed))

    def test_6_a_memo_is_never_the_persons_words(self):
        self.backlog("add", TITLE, "--source", SAID, "--note", "처음 본 일", "--verify", "새 이름이 보임")
        written = self.text()
        self.assertIn("nothing written", self.backlog("add", TITLE, "--source", SAID, "--note", "처음 본 일", "--verify", "새 이름이 보임"))
        self.assertEqual(self.text(), written, "the same command twice adds nothing")
        self.backlog("add", TITLE, "--note", "감독의 메모")
        self.assertIn("  note2: 감독의 메모\n", self.text())
        self.backlog("add", TITLE, "--source", "독립 검토", "--note", "검토 메모")
        self.assertNotIn("correction:", self.text())
        self.backlog("add", TITLE, "--source", AGAIN)
        self.assertRegex(self.text(), rf"\n  correction: {re.escape(AGAIN)} · at [0-9T:-]+Z\n")
        # An agent's own job is shown an installed one of its topic, and is not told to write the person's words.
        self.backlog("add", SECOND_TITLE, "--topic", "모델", "--source", SAID)
        self.backlog("close", SECOND_TITLE, "--text", DONE)
        out = self.backlog("add", "Seen in a review", "--topic", "모델", "--source", "a review")
        self.assertIn(DONE, out)
        self.assertNotIn("--correction", out)
        self.assertNotIn(DONE, self.backlog("add", "Codex 패널 MODEL 검토", "--source", "a review"))

    def test_7_any_other_job_closes_as_before(self):
        for source in ("PR #2533 독립 검토", "감독의 관찰", None):
            with self.subTest(source):
                self.backlog("add", "Panel shows the wrong count", "--kind", "fix", *(("--source", source) if source else ()))
                out = self.backlog("close", "Panel shows", "--text", "fixed by #1234")
                self.assertRegex(out, r'^Closed "Panel shows the wrong count" from \S+ into \S+\. Backlog: 0 topics · 0 items\.\n$')
                self.assertRegex(self.text(self.closed), r"  closed: [0-9-]+ fixed by #1234\n$")
        self.backlog("add", "Panel shows the wrong count", "--campaign", "c1")
        self.assertIn("Added", self.backlog("add", "Panel shows the wrong count", "--campaign", "c2"))

    def test_8_an_old_file_reads_as_it_did(self):
        old = (f"# Backlog\n갱신 2026-12-22 09:00\n\n## c1\n### t\n- {TITLE}\n  date: 2026-12-16\n  kind: fix\n  state: ready\n  source: 독립 검토\n"
               f"  verify: 새 이름이 보임\n  route: {FIRST} · linked 2026-12-16T01:00:00Z\n  correction: 아직도 그렇다 · at 2026-12-17T01:00:00Z\n"
               "- Fenced\n  source: 사용자 말씀\n  ```\n  installed: 2020-01-01 in a fence\n  ```\n- Wrong day\n  installed: 2026-13-45 x\n")
        self.file.write_text(old, encoding="utf-8")
        job = self.job()
        self.assertEqual((job["state"], job["said"], job["installed"], self.counts()["total"], self.counts()["installed"]), ("ready", "아직도 그렇다", None, 3, 0))
        self.assertIn((None, "verify: 새 이름이 보임"), job["lines"])
        self.assertIn("The person said: 아직도 그렇다\nDone means: 새 이름이 보임\n", self.backlog("close", TITLE))
        self.backlog("close", "Fenced")
        self.assertEqual((self.counts()["total"], self.counts()["installed"]), (1, 2))
        self.assertIn("invalid choice: 'evidence'", self.backlog("evidence", TITLE, ok=False))

    def test_9_the_work_can_be_linked_and_a_finished_route_names_its_job(self):
        self.backlog("add", TITLE, "--source", SAID)
        self.backlog("add", TITLE + " 후속 정리")                         # a title sharing the prefix
        self.assertIn("no second job added", self.backlog("add", TITLE, "--verify", "새 이름이 보임", "--route", FIRST))
        self.assertIn("matches 2 jobs", self.backlog("link", TITLE, FIRST, "--verify", "다른 기준", ok=False))
        self.assertEqual((self.text().count("verify:"), self.text().count(f"route: {FIRST}")), (1, 1))
        self.assertIn("not a route id", self.backlog("link", TITLE + " 후속", "not-a-route", ok=False))
        self.assertIn("is not registered under", self.backlog("link", TITLE + " 후속", "rt-" + "e" * 16))
        self.backlog("link", TITLE + " 후속", SECOND)
        self.assertIn("nothing written", self.backlog("link", TITLE + " 후속", SECOND))
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            line, = backlog.route_close_notices({"route_id": SECOND, "artifact_root": str(self.root)})
        self.assertTrue(line.endswith(f"linked to route {SECOND} · close: hearting run backlog close '{TITLE} 후속 정리'"), line)


class OneCountTest(Case):
    """The panel, its board, the entrance and the command say one number for what is left and one beside it for what is installed."""

    def setUp(self):
        super().setUp()
        day = datetime.date.today()                                     # (an installed job leaves the list eight days after its day)
        self.file.write_text("# Backlog\n갱신 2026-12-23 09:00\n\n## c1\n### Kept\n- Left one\n  kind: fix\n  date: 2026-12-20\n  state: ready\n"
                             f"- Installed one\n  installed: {day} v1\n  kind: fix\n  date: 2026-12-22\n  state: discuss\n  priority: 1\n  source: the person\n"
                             f"### Gone\n- Installed two\n  installed: {day} v1\n  kind: task\n  source: the user's words\n", encoding="utf-8")
        from fleet import session_status
        import session_shell
        self.status, self.shell = session_status, session_shell
        patch = mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root))
        patch.start()
        self.addCleanup(patch.stop)

    def board(self):
        return self.shell._status_popup({"harness": "claude", "sid": "00000000-0000-4000-8000-000000000001"}, {
            "cwd": str(self.root), "routes": [], "status": {}, "part": "list", "own": "", "open": "", "indent": 0}, 96, 256, False, "backlog")

    def test_every_place_counts_by_the_one_rule(self):
        import artifact_entrance as E
        panel, entry = self.status.panel_lists(self.root, {})["backlog"], E._backlog(self.root)
        self.assertEqual([panel["counts"][name] for name in ("topics", "items", "installed", "fix", "discuss")], [1, 1, 2, 1, 0])
        self.assertEqual((panel["total"], [row["text"] for row in panel["items"]], [row["text"] for row in panel["topic_rows"]]), (1, ["Left one"], ["Kept"]))
        self.assertEqual((entry["topics"], entry["items"], entry["installed"], entry["kinds"]["fix"]), (1, 1, 2, 1))
        self.assertIn("1 topics · 1 items · 2 installed, not seen working yet.", self.backlog("note", "Left one", "x"))
        board = self.board()["board"]
        self.assertEqual((board["total"], board["sent"], board["counts"]["installed"], board["counts"]["topics"], len(board["topics"])), (1, 3, 2, 1, 2))
        with mock.patch.object(B, "INSTALLED_APART", False):        # (the other answers the person may give, at that one place)
            counts = self.counts()
            self.assertEqual((counts["total"], counts["installed"], counts["discuss"], counts["topics"]), (3, 0, 1, 2))
        with mock.patch.object(B, "INSTALLED_DAYS", 0), mock.patch.object(backlog, "_root", lambda: self.root):
            args = backlog.argparse.Namespace(command="close", title="Left one", text="v2", seen=None)
            backlog._write(lambda *files: backlog._change_block(files[0], files[1], args, *files[2:]), closing=True)
            self.assertEqual((B.jobs(B.parse(self.text().splitlines())), self.text(self.closed).count("  closed: ")), ([], 3))

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_board_and_the_records_head_draw_them_apart(self):
        answer = self.root / "answer.json"
        answer.write_text(json.dumps(self.board()), encoding="utf-8")
        script = r"""const board=require(process.argv[1]+'/backlog-board.cjs'),b=board.fromAnswer(JSON.parse(require('fs').readFileSync(process.argv[2],'utf8')));
const bs=board.newState(b),t={sel:'',fold:new Set(),items:new Set()};board.prepare(b,bs,t);
const show=()=>board.entries(b,bs,{width:96}).map(e=>e.rows.map(r=>r.map(p=>p.text).join('')).join('\n')).join('\n');
const out=[show()];board.setAxis(b,bs,t,'kind');out.push(show());board.cycleFilter(b,bs,t);out.push(show());process.stdout.write(JSON.stringify(out));"""
        done = subprocess.run(["node", "-e", script, str(SHELL), str(answer)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        topic, kind, discuss = json.loads(done.stdout)
        self.assertIn("1 topics · 1 items · 2 installed · FIX 1 · TASK 0 · TBD 0 · NOTE 0", topic)
        self.assertIn("showing 1 · Discuss 0", topic)
        for view in (topic, kind):
            groups = [line.strip() for line in view.splitlines() if line.strip().startswith("▸")]
            self.assertEqual((len(groups), groups[-1]), (2, "▸ Installed · not seen working yet 2"))
        self.assertIn("nothing matches", discuss)


if __name__ == "__main__":
    unittest.main()
