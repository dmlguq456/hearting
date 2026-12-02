"""12-03 (the person, from another project's window: "하팅에 백로그 관련 버그 리포팅해라. 너네들이 백로그를 정식 경로를 모른다고"):
`hearting run backlog add` writes one job into the one `<artifact root>/backlog.md` in the rule's form (core/ARTIFACT_META.md
`backlog.md`), and the three start documents say to use it.  Each scene runs the command as a session would, through
`tools/install/harness.sh run backlog add`, in a made-up project under this run's private temp folder.

1. no file: the rule's head and one job, and the line names the path and the count;
2. a file: the job lands in its place and every other line keeps its bytes (topics, no or many blank lines at the end, CRLF);
3. `backlog_items.parse` reads back every line written; 4. the person's words land unchanged, and a line break inside a value
does not end the job; 5. `priority:` only when given and readable; 6. a linked worktree or a subfolder writes to the primary
checkout's root, a folder outside git to its own; 7. a write cut before the swap leaves the old file, and the bytes before the
last write come back; 8. writers at once all land; 9. the same title in the same place is one job; 10. the start documents.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import fcntl
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities")]
import backlog_items as B  # noqa: E402

STAMP = re.compile(rb"\xea\xb0\xb1\xec\x8b\xa0 ([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})")      # `갱신 YYYY-MM-DD HH:MM`
DOC = """# Sample backlog
갱신 2026-11-26 09:30

## 2026-11-29_sample-a
- Loose job
  kind: note

### 질문에 한 번 답하면 어디로 갔는지 안다
- Answer goes somewhere
  date: 2026-11-27
  kind: task
```text
- not a job
```
- Second answer job
  note: kept

### 패널에서 백로그를 주제로 본다
- Board by topic

## Unassigned
- Old loose one
"""


def env():
    out = dict(os.environ, AGENT_HOME=str(ROOT))
    out.pop("AGENT_ARTIFACT_ROOT", None)
    return out


def add(cwd, *args, stdin=None, ok=True):
    done = subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", "add", *args], cwd=cwd, env=env(),
                          input=stdin, capture_output=True, text=True, timeout=120)
    if ok:
        assert done.returncode == 0, done.stderr
    return done


def where(parsed, title):
    return [(heading, job) for heading, job in B.jobs(parsed) if job["title"] == title]


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="blg-")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.project = self.home / "project"
        (self.project / ".agent_reports").mkdir(parents=True)
        self.file = self.project / ".agent_reports" / "backlog.md"

    def parsed(self):
        return B.parse(self.file.read_text(encoding="utf-8").splitlines())

    def assertOneInsertion(self, old, new):
        """``new`` is ``old`` with its `갱신` time refreshed and one run of bytes put in: no other byte moved or changed."""
        stamp = STAMP.search(new)
        refreshed = STAMP.sub(lambda found: b"\xea\xb0\xb1\xec\x8b\xa0 " + stamp.group(1), old, count=1) if stamp else old
        same = next((i for i, (a, b) in enumerate(zip(refreshed, new)) if a != b), min(len(refreshed), len(new)))
        self.assertGreater(len(new), len(refreshed))
        self.assertTrue(new.endswith(refreshed[same:]), (old, new))
        return new[same:len(new) - len(refreshed) + same]


class OneWriteTest(Case):
    def test_1_a_project_without_the_file_gets_the_rule_head_and_one_job(self):
        done = add(self.project, "First job", "--kind", "task")
        text = self.file.read_text(encoding="utf-8")
        today = datetime.date.today().isoformat()
        self.assertRegex(text, r"\A# Backlog\n갱신 [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}\n\n## Unassigned\n- First job\n"
                               rf"  date: {today}\n  kind: task\n\Z")
        self.assertIsNotNone(self.parsed()["updated"])
        self.assertIn(str(self.file), done.stdout)
        self.assertIn("0 topics · 1 items", done.stdout)
        self.assertEqual(done.stdout.count("\n"), 1)                               # one line a session can pass on

    def test_2_an_existing_file_keeps_every_other_line_byte_for_byte(self):
        topic, other = "질문에 한 번 답하면 어디로 갔는지 안다", "패널에서 백로그를 주제로 본다"
        plans = [  # (arguments, campaign, topic, the title the new job follows in the document's order)
            (["--campaign", "2026-11-29_sample-a", "--topic", topic], "2026-11-29_sample-a", topic, "Second answer job"),
            (["--campaign", "2026-11-29_sample-a", "--topic", f"  {other} "], "2026-11-29_sample-a", other, "Board by topic"),
            (["--campaign", "2026-11-29_sample-a"], "2026-11-29_sample-a", None, "Loose job"),
            (["--campaign", "2026-11-29_sample-a", "--topic", "새 결과"], "2026-11-29_sample-a", "새 결과", "Board by topic"),
            ([], "Unassigned", None, "Old loose one"),
            (["--campaign", "2026-12-03_new", "--topic", "T"], "2026-12-03_new", "T", "Old loose one"),
        ]
        shapes = {"as written": DOC, "no break at the end": DOC.rstrip("\n"), "blank lines at the end": DOC + "\n\n\n",
                  "CRLF mixed": DOC.replace("\n", "\r\n", 9)}
        for shape, doc in shapes.items():
            for args, campaign, topic_name, follows in plans:
                with self.subTest(shape=shape, args=args):
                    old = doc.encode("utf-8")
                    self.file.write_bytes(old)
                    add(self.project, "New job", "--kind", "fix", *args)
                    new = self.file.read_bytes()
                    piece = self.assertOneInsertion(old, new)
                    self.assertIn(b"- New job", piece)
                    parsed = B.parse(new.decode("utf-8").splitlines())
                    order = [job["title"] for _heading, job in B.jobs(parsed)]
                    self.assertEqual(order[order.index("New job") - 1], follows)
                    [(heading, job)] = where(parsed, "New job")
                    self.assertEqual((heading, job["topic"], job["kind"]), (campaign, topic_name, "fix"))
                    self.assertEqual(B.counts(parsed)["total"], 6)
                    if shape == "CRLF mixed" and campaign == "2026-11-29_sample-a" and topic_name is None:
                        self.assertIn(b"- New job\r\n", piece)                    # the break of the lines around it
                    if shape == "blank lines at the end":
                        self.assertTrue(new.endswith(b"\n\n\n\n"))

    def test_3_the_reader_reads_back_every_line_written(self):
        add(self.project, "Read me back", "--campaign", "2026-12-03_c", "--topic", "결과", "--kind", "task", "--area", "Routing",
            "--state", "waiting", "--source", "the person, in review", "--note", "what was seen", "--priority", "3")
        add(self.project, "No order", "--campaign", "2026-12-03_c", "--topic", "결과")
        parsed = self.parsed()
        [(heading, job)] = where(parsed, "Read me back")
        self.assertEqual((heading, job["topic"], job["kind"], job["area"], job["state"], job["date"], job["source"], job["note"],
                          job["priority"]),
                         ("2026-12-03_c", "결과", "task", "Routing", "waiting", datetime.date.today().isoformat(),
                          "the person, in review", "what was seen", 3))
        [(_heading, plain)] = where(parsed, "No order")
        self.assertEqual((plain["topic"], plain["kind"], plain["priority"]), ("결과", None, None))
        self.assertEqual(B.counts(parsed)["topics"], 1)

    def test_4_the_persons_words_land_unchanged_and_a_break_does_not_end_the_job(self):
        words = "\"백로그에 기록해줘\" — `backlog.md`에 'x' $(echo no) \\n 그대로   "
        said = self.home / "said.txt"
        said.write_text(words + "\n", encoding="utf-8")
        add(self.project, "From a file", "--source-file", str(said))
        add(self.project, "From stdin", "--note-file", "-", stdin=words)
        add(self.project, "From the line", "--source", words)
        raw = self.file.read_text(encoding="utf-8")
        self.assertEqual(raw.count(f"  source: {words}\n"), 2)
        self.assertEqual(raw.count(f"  note: {words}\n"), 1)
        many = "first line\n- a fake job\n## A fake campaign\nkind: note\n```\n\nlast after a separator"
        add(self.project, "Many lines", "--kind", "fix", "--source", many)
        parsed = self.parsed()
        self.assertEqual(B.counts(parsed)["total"], 4)
        self.assertEqual([group["heading"] for group in parsed["groups"]], ["Unassigned"])
        [(_heading, job)] = where(parsed, "Many lines")
        self.assertEqual(job["kind"], "fix")
        self.assertEqual([value for name, value in job["lines"] if name == "source"], [piece.strip() for piece in many.splitlines()])
        self.assertEqual(where(parsed, "From a file")[0][1]["source"], words.strip())

    def test_5_priority_only_when_given_and_only_a_readable_one(self):
        add(self.project, "No order given")
        self.assertNotIn("priority:", self.file.read_text(encoding="utf-8"))
        before = self.file.read_bytes()
        for value in ("0", "-1", "first", "1.5", "1234567", "+2"):
            with self.subTest(value=value):
                done = add(self.project, "Ranked", f"--priority={value}", ok=False)
                self.assertEqual(done.returncode, 2)
                self.assertIn("is not read as an order", done.stderr)
                self.assertEqual(self.file.read_bytes(), before)
        help_text = add(self.project, "--help").stdout
        self.assertIn("only when the person gave the order", " ".join(help_text.split()))


class PlaceTest(Case):
    def git(self, *args, cwd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True,
                       capture_output=True, env=env())

    def test_6_a_worktree_or_a_subfolder_writes_to_the_primary_root_and_a_plain_folder_to_its_own(self):
        primary, linked = self.home / "repo", self.home / "repo-wt"
        (primary / "sub" / "deep").mkdir(parents=True)
        self.git("init", "-q", cwd=primary)
        self.git("commit", "-q", "--allow-empty", "-m", "init", cwd=primary)
        self.git("worktree", "add", "-q", str(linked), cwd=primary)
        (linked / "sub" / "deep").mkdir(parents=True)
        add(linked / "sub" / "deep", "From the worktree")
        done = add(primary / "sub", "From a subfolder")
        canonical = primary / ".agent_reports" / "backlog.md"
        self.assertEqual([job["title"] for _h, job in B.jobs(B.parse(canonical.read_text(encoding="utf-8").splitlines()))],
                         ["From the worktree", "From a subfolder"])
        self.assertFalse((linked / ".agent_reports" / "backlog.md").exists())
        self.assertIn(str(canonical.resolve()), done.stdout)
        plain = self.home / "plain"
        plain.mkdir()
        add(plain, "Outside git")
        self.assertTrue((plain / ".agent_reports" / "backlog.md").is_file())

    def test_7_a_write_cut_before_the_swap_leaves_the_old_file_and_the_last_bytes_come_back(self):
        add(self.project, "Kept job")
        old = self.file.read_bytes()
        cut = ("import os, sys\nsys.path.insert(0, sys.argv[1])\nimport backlog\nreal = os.replace\n"
               "os.replace = lambda a, b: os._exit(9) if str(b).endswith('/backlog.md') else real(a, b)\n"
               "backlog.main(['add', 'Cut job'])\n")
        done = subprocess.run([sys.executable, "-c", cut, str(ROOT / "utilities")], cwd=self.project, env=env(), capture_output=True)
        self.assertEqual(done.returncode, 9)
        self.assertEqual(self.file.read_bytes(), old)                               # the old file, whole
        add(self.project, "Next job")
        backup = self.file.parent / ".backlog.md.bak"
        self.assertEqual(backup.read_bytes(), old)                                 # the bytes the last write replaced
        self.assertEqual([path.name for path in self.file.parent.iterdir() if path.name.endswith(".bak")], [".backlog.md.bak"])
        self.file.write_bytes(backup.read_bytes())
        self.assertEqual([job["title"] for _h, job in B.jobs(self.parsed())], ["Kept job"])

    def test_8_writers_at_once_all_land(self):
        lock = self.file.parent / ".backlog.md.lock"
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            waiting = subprocess.Popen(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", "add", "Waited"],
                                       cwd=self.project, env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(1.0)
            self.assertIsNone(waiting.poll())                                      # it waits for the writer before it
            self.assertFalse(self.file.exists())
        self.assertEqual(waiting.wait(timeout=60), 0)
        runs = [subprocess.Popen(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", "add", f"Writer {n}", "--topic", "T"],
                                 cwd=self.project, env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(6)]
        self.assertEqual([run.wait(timeout=120) for run in runs], [0] * 6)
        for run in runs:
            run.stdout.close()
            run.stderr.close()
        waiting.stdout.close()
        waiting.stderr.close()
        titles = sorted(job["title"] for _h, job in B.jobs(self.parsed()))
        self.assertEqual(titles, sorted(["Waited"] + [f"Writer {n}" for n in range(6)]))
        self.assertEqual(self.file.read_text(encoding="utf-8").count("  date: "), 7)

    def test_9_the_same_title_in_the_same_place_is_one_job(self):
        add(self.project, "Only once", "--topic", "T")
        before = self.file.read_bytes()
        done = add(self.project, "Only once", "--topic", " T ")
        self.assertIn("already open", done.stdout)
        self.assertIn("1 topics · 1 items", done.stdout)
        self.assertEqual(self.file.read_bytes(), before)
        add(self.project, "Only once", "--topic", "Another")                     # another place: another job
        self.assertEqual(len(where(self.parsed(), "Only once")), 2)


class StartDocumentTest(unittest.TestCase):
    def test_10_the_three_start_documents_carry_the_same_action_line(self):
        lines = {}
        for name in ("core/fragments/bootstrap-body.md", "adapters/claude/CLAUDE.md", "adapters/codex/AGENTS.md", "adapters/opencode/AGENTS.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            found = [line for line in text.splitlines() if "hearting run backlog add" in line]
            self.assertEqual(len(found), 1, name)
            self.assertNotIn("- Put-off work, its topics and closing it", text, name)
            lines[name] = found[0]
        self.assertEqual(len(set(lines.values())), 1, lines)
        line = next(iter(lines.values()))
        for part in ("Asked to backlog", "only `<artifact root>/backlog.md`", "no dated or campaign copy", "`core/ARTIFACT_META.md` `backlog.md`"):
            self.assertIn(part, line)


if __name__ == "__main__":
    unittest.main()
