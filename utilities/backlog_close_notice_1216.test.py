"""12-16: a finished PR or route names the open backlog jobs whose last memo names it, each with the command that closes it.

Nothing is closed by itself: the line goes to stderr, and the merge and finish results stay as they are even when the
backlog is missing or broken.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import copy
import importlib.util
import io
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities")]
import backlog  # noqa: E402
import backlog_items as B  # noqa: E402


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "utilities" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = load("merge_line_notice", "merge-line.py")

DOC = """# Backlog
갱신 2026-12-16 09:00

## camp
### topic
- Last memo names the PR
  note: seen
  note2: [12-16] fixed by PR #12, installed
- Earlier memo only names the PR
  note: PR #12 opened
  note2: still waiting on the person
- A longer number is another PR
  note: PR #123 merged
- Not a memo line
  source: PR #12
- Named by route and branch
  note: rt-0123456789abcdef 병합 대기
- Branch with a particle
  note: 가지 fix-the-thing에서 작업 중
- A longer branch is another branch
  note: fix-the-thing-2 와 rt-0123456789abcdef0
- Prefix of another
  note: PR #7
- Prefix of another, longer
  note: PR #9
- It's quoted "here"
  note: PR #8
"""


class Noting(unittest.TestCase):
    def titles(self, *refs, text=DOC):
        return [title for title, _ref in B.noting(text.splitlines(), refs)]

    def test_only_the_last_memo_line_counts(self):
        self.assertEqual(self.titles("#12"), ["Last memo names the PR"])

    def test_route_and_branch_are_read_whole(self):
        self.assertEqual(self.titles("rt-0123456789abcdef"), ["Named by route and branch"])
        self.assertEqual(self.titles("fix-the-thing"), ["Branch with a particle"])

    def test_a_job_is_named_once(self):
        self.assertEqual(B.noting(DOC.splitlines(), ["#12", "#12"]), [("Last memo names the PR", "#12")])

    def test_a_long_job_still_reads_its_last_memo(self):
        lines = ["## c", "- Long one"] + [f"  note{n}: step" for n in range(2, 80)] + ["  note80: PR #5"]
        self.assertEqual(self.titles("#5", text="\n".join(lines)), ["Long one"])

    def test_closed_jobs_are_not_in_the_open_file(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "backlog.md").write_text("## c\n- Still open\n  note: other\n", encoding="utf-8")
            (Path(temp) / "backlog-closed.md").write_text("## c\n- Done\n  note: PR #12\n  closed: 2026-12-16\n",
                                                          encoding="utf-8")
            self.assertEqual(backlog.close_notices({"#12": "PR #12을"}, "PR #12 병합", root=temp), [])

    def test_the_parse_other_readers_use_is_unchanged(self):
        self.assertFalse(any("memo" in job for _h, job in B.jobs(B.parse(DOC.splitlines()))))


@mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
class Notices(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        self.root = self.project / ".agent_reports"
        self.root.mkdir()
        self.file = self.root / "backlog.md"
        self.file.write_text(DOC, encoding="utf-8")

    def lines(self, ref):
        return backlog.close_notices({ref: f"PR {ref}을"}, f"PR {ref} 병합", root=self.root)

    def test_the_printed_command_closes_exactly_that_job(self):
        for ref, title in (("#12", "Last memo names the PR"), ("#8", 'It\'s quoted "here"')):
            with self.subTest(ref=ref):
                (line,) = self.lines(ref)
                self.assertNotIn("\n", line)
                self.assertTrue(line.startswith(f'backlog: "{title}" — 마지막 메모가 PR {ref}을 적음 · 닫기: '), line)
                command = shlex.split(line.split("닫기: ", 1)[1])
                self.assertEqual(command[:4], ["hearting", "run", "backlog", "close"])
                env = dict(os.environ, AGENT_HOME=str(ROOT))
                env.pop("AGENT_ARTIFACT_ROOT", None)
                done = subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), *command[1:]], cwd=self.project,
                                      env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn(title, self.file.read_text(encoding="utf-8"))
                self.assertIn(title, (self.root / "backlog-closed.md").read_text(encoding="utf-8"))

    def test_a_title_that_picks_two_jobs_gets_no_command(self):
        (line,) = self.lines("#7")
        self.assertNotIn("hearting run backlog close", line)
        self.assertIn(f"이 제목으로는 한 항목만 고를 수 없어 {self.file}에서 직접 닫기", line)
        (line,) = self.lines("#9")      # the longer title picks only itself
        self.assertIn("hearting run backlog close 'Prefix of another, longer'", line)

    def test_reading_changes_nothing(self):
        before = sorted((path.name, path.read_bytes()) for path in self.root.iterdir())
        self.lines("#12")
        self.assertEqual(sorted((path.name, path.read_bytes()) for path in self.root.iterdir()), before)

    def test_route_notices_name_the_id_and_a_task_branch_but_not_main(self):
        git = lambda *args: subprocess.run(["git", "-C", str(self.project), *args], check=True, capture_output=True)
        git("init", "-q", "-b", "main")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
        route = {"route_id": "rt-0123456789abcdef", "cwd": str(self.project), "source_commit": "abc",
                 "artifact_root": str(self.root)}
        self.file.write_text(DOC + "- Mentions main\n  note: main 에 병합\n", encoding="utf-8")
        self.assertEqual(len(backlog.route_close_notices(route)), 1)
        git("switch", "-q", "-c", "fix-the-thing")
        said = backlog.route_close_notices(route)
        self.assertEqual(len(said), 2, said)
        self.assertIn("rt-0123456789abcdef route를 적음", said[0])
        self.assertIn("fix-the-thing 가지를 적음", said[1])
        self.assertIn("--text 'rt-0123456789abcdef 완료'", said[1])

    def test_english_and_undeclared_route_and_ambiguous_notice(self):
        git = lambda *args: subprocess.run(["git", "-C", str(self.project), *args], check=True, capture_output=True)
        git("init", "-q", "-b", "fix-the-thing")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
        route = {"route_id": "rt-0123456789abcdef", "cwd": str(self.project), "source_commit": "abc",
                 "artifact_root": str(self.root)}
        for language in ("en", ""):
            with self.subTest(language=language), mock.patch.dict(os.environ, {
                    "FLEET_NOW_LANG": language, "HOME": str(self.project),
                    "XDG_CONFIG_HOME": str(self.project / "config"), "CLAUDE_CONFIG_DIR": str(self.project / "claude")}):
                lines = backlog.route_close_notices(route)
                self.assertIn("last memo mentions route rt-0123456789abcdef · close:", lines[0])
                self.assertIn("last memo mentions branch fix-the-thing · close:", lines[1])
                self.assertIn("--text 'rt-0123456789abcdef completed'", lines[1])
                (line,) = backlog.close_notices({"#7": "PR #7"}, "PR #7 merged", root=self.root)
                self.assertIn(f"this title does not select a single item; close it manually in {self.file}", line)


class FakeGitHub:
    base, identity = "main", "github.com/example/notice"

    def __init__(self, conclusion="SUCCESS"):
        self.current = {"state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": "head1",
                        "mergeable": "MERGEABLE", "statusCheckRollup": [
                            {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED", "conclusion": conclusion}]}

    def snapshot(self, pr):
        return copy.deepcopy(self.current)

    def base_head(self):
        return "base1"

    def contains_base(self, base, head):
        return True

    def merge(self, pr, head):
        return "merge1"


@mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
class MergeLine(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def run_main(self, conclusion="SUCCESS"):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(M, "GitHub", lambda: FakeGitHub(conclusion)), \
                mock.patch.object(sys, "argv", ["merge-line.py", "12"]), \
                mock.patch.object(M.signal, "signal"), \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state"),
                                             "AGENT_ARTIFACT_ROOT": str(self.root)}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = M.main()
        return code, out.getvalue(), err.getvalue()

    def test_a_merge_names_the_job_on_stderr_and_keeps_stdout(self):
        plain = self.run_main()
        self.assertEqual(plain, (0, "merge-line: turn PR=#12\nmerge-line: merged PR=#12 head=head1 commit=merge1\n", ""))
        (self.root / "backlog.md").write_text(DOC, encoding="utf-8")
        code, out, err = self.run_main()
        self.assertEqual((code, out), plain[:2])
        self.assertEqual(err.splitlines(), [
            'backlog: "Last memo names the PR" — 마지막 메모가 PR #12을 적음 · 닫기: '
            "hearting run backlog close 'Last memo names the PR' --text 'PR #12 병합'"])

    def test_english_and_undeclared_merge_notice(self):
        (self.root / "backlog.md").write_text(DOC, encoding="utf-8")
        for language in ("en", ""):
            with self.subTest(language=language), mock.patch.dict(os.environ, {
                    "FLEET_NOW_LANG": language, "HOME": str(self.root),
                    "XDG_CONFIG_HOME": str(self.root / "config"), "CLAUDE_CONFIG_DIR": str(self.root / "claude")}):
                code, out, err = self.run_main()
                self.assertEqual(code, 0)
                self.assertIn("merge-line: merged PR=#12", out)
                self.assertEqual(err.splitlines(), [
                    'backlog: "Last memo names the PR" — last memo mentions PR #12 · close: '
                    "hearting run backlog close 'Last memo names the PR' --text 'PR #12 merged'"])

    def test_a_failed_merge_says_nothing_about_the_backlog(self):
        (self.root / "backlog.md").write_text(DOC, encoding="utf-8")
        code, _out, err = self.run_main("FAILURE")
        self.assertEqual((code, err), (1, ""))

    def test_a_broken_backlog_leaves_the_merge_a_success(self):
        path = self.root / "backlog.md"
        for name, make in (("bytes", lambda: path.write_bytes(b"\xff\xfe\x00- x\n## \xff\n- y\n  note: #1\xff")),
                           ("folder", lambda: path.mkdir()),
                           ("unreadable", lambda: (path.write_text(DOC, encoding="utf-8"), path.chmod(0)))):
            with self.subTest(name):
                make()
                code, out, _err = self.run_main()
                self.assertEqual(code, 0)
                self.assertIn("merge-line: merged PR=#12", out)
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()

    def test_a_reminder_that_raises_leaves_the_merge_a_success(self):
        for failure in (RuntimeError("x"), SystemExit("x"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__), \
                    mock.patch.object(backlog, "close_notices", side_effect=failure), \
                    mock.patch.dict(sys.modules, {"backlog": backlog}):
                self.assertEqual(self.run_main()[0], 0)


@mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
class Finish(unittest.TestCase):
    """The public ``finish`` command, over the direct inline fixture of ``inline_finish.test.py``."""

    @classmethod
    def setUpClass(cls):
        cls.fixtures = load("inline_finish_notice_fixture", "inline_finish.test.py")

    def finish(self, write):
        fixture = self.fixtures.PublicInlineFinishTest("test_public_finish_seals_and_exact_replay_returns_one_receipt")
        fixture.setUp()
        try:
            write(fixture.root / "backlog.md", fixture.route["route_id"])
            done = fixture.finish()
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["schema"], "finish_receipt_v1")
            return fixture.route["route_id"], done.stderr
        finally:
            fixture.tearDown()

    def test_finish_names_the_job_that_names_the_route(self):
        route_id, err = self.finish(lambda path, route_id: path.write_text(
            f"## c\n- Waiting on this route\n  note: {route_id} 진행\n", encoding="utf-8"))
        self.assertIn(f'backlog: "Waiting on this route" — 마지막 메모가 {route_id} route를 적음 · 닫기: '
                      f"hearting run backlog close 'Waiting on this route' --text '{route_id} 완료'", err)

    def test_finish_uses_english(self):
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            route_id, err = self.finish(lambda path, route_id: path.write_text(
                f"## c\n- Waiting on this route\n  note: {route_id} 진행\n", encoding="utf-8"))
        self.assertIn(f'backlog: "Waiting on this route" — last memo mentions route {route_id} · close: '
                      f"hearting run backlog close 'Waiting on this route' --text '{route_id} completed'", err)

    def test_finish_succeeds_without_a_backlog_or_with_a_broken_one(self):
        for name, write in (("missing", lambda path, _id: None), ("folder", lambda path, _id: path.mkdir())):
            with self.subTest(name):
                self.assertNotIn("backlog:", self.finish(write)[1])


if __name__ == "__main__":
    unittest.main()
