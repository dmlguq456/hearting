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
After the review (12-03): 11. a hand edit saved between the read and the swap is kept (the write starts over from it), and a file
that keeps changing is left alone; 12. a held lock is waited for a while, then named; 13. the check before writing refuses a job the
reader would not find, `갱신` moves and the file's mode stays; 14. a file over the readers' limit is written and said, and a root
that cannot be written to is one line, not a traceback. After the second review: 15. a hand edit at either side of the backup
rename stays; 16. an empty file replaces an older backup; 17. an intervening mode change or symlink is respected.
After the third review: 18. a failed backup rename reports the successful addition and the preserved recovery file.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import fcntl
import re
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities")]
import backlog_items as B  # noqa: E402
from artifact_entrance import MAX_BACKLOG_BYTES  # noqa: E402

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

    def inside(self, script, *argv, cwd=None):
        """The command run in a process whose ``script`` changes one thing first (``sys.argv[1]`` is the utilities folder)."""
        return subprocess.run([sys.executable, "-c", script, str(ROOT / "utilities"), *argv], cwd=cwd or self.project, env=env(),
                              capture_output=True, text=True, timeout=120)

    def assertOneInsertion(self, old, new):
        """``new`` is ``old`` with its `갱신` time refreshed and one run of bytes put in: no other byte moved or changed."""
        stamp = STAMP.search(new)
        refreshed = STAMP.sub(lambda found: b"\xea\xb0\xb1\xec\x8b\xa0 " + stamp.group(1), old, count=1) if stamp else old
        same = next((i for i, (a, b) in enumerate(zip(refreshed, new)) if a != b), min(len(refreshed), len(new)))
        self.assertGreater(len(new), len(refreshed))
        self.assertTrue(new.endswith(refreshed[same:]), (old, new))
        return new[same:len(new) - len(refreshed) + same]


class OneWriteTest(Case):
    def test_list_shows_only_open_jobs_and_leaves_the_document_alone(self):
        self.file.parent.mkdir(exist_ok=True)
        raw = "## Mine\n- First job\n  state: ready\n- Second job\n  state: waiting\n- Third job\n- Sent\n  installed: 2026-01-01 done\n"
        self.file.write_text(raw)
        done = subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", "list"],
                              cwd=self.project, env=env(), text=True, capture_output=True, check=True)
        self.assertEqual([s.split(maxsplit=1) for s in done.stdout.splitlines()],
                         [["ready", "First job"], ["waiting", "Second job"], ["—", "Third job"]])
        self.assertEqual(self.file.read_text(), raw)

    def test_1_a_project_without_the_file_gets_the_rule_head_and_one_job(self):
        done = add(self.project, "First job", "--kind", "task")
        text = self.file.read_text(encoding="utf-8")
        today = datetime.date.today().isoformat()
        self.assertRegex(text, r"\A# Backlog\n갱신 [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}\n\n## Unassigned\n- First job\n"
                               rf"  date: {today}\n  kind: task\n\Z")
        self.assertIsNotNone(self.parsed()["updated"])
        self.assertTrue(done.stdout.startswith(f"Created {self.file} and added"), done.stdout)
        self.assertIn("0 topics · 1 items", done.stdout)
        self.assertEqual(done.stdout.count("\n"), 1)                               # one line a session can pass on
        self.assertFalse(self.file.with_name(".backlog.md.bak").exists())
        self.assertTrue(add(self.project, "Second job").stdout.startswith(f'Added "Second job" to {self.file}'))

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
        help_text = " ".join(add(self.project, "--help").stdout.split())
        self.assertIn(
            "--priority PRIORITY 1 for work the person requested, 2 for defects that stop work, "
            "3 for the rest. Keep or raise any priority the person set.",
            help_text,
        )
        self.assertIn("example: hearting run backlog add 'Panel shows the wrong count'", help_text)
        missing = add(self.project, "Ranked", "--source-file", str(self.home / "missing.txt"), ok=False)
        self.assertEqual((missing.returncode, missing.stderr.count("\n")), (1, 1), missing.stderr)
        self.assertIn("cannot read --source-file", missing.stderr)
        self.assertEqual(self.file.read_bytes(), before)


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


HAND = """import sys, tempfile
sys.path.insert(0, sys.argv[1])
import backlog
real, edits = tempfile.mkstemp, []
def hand(*args, **kwargs):
    if "backlog.md" in kwargs.get("prefix", "") and (sys.argv[3] == "always" or not edits):
        edits.append(1)
        with open(sys.argv[2], "a", encoding="utf-8") as handle:
            handle.write(f"- Added by hand {len(edits)}\\n")
    return real(*args, **kwargs)
tempfile.mkstemp = hand
backlog.main(["add", sys.argv[4]])
"""


SAVE_AT_BACKUP = r"""import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import backlog
body, when = Path(sys.argv[2]), sys.argv[3]
editor = r'''
import os, sys
from pathlib import Path
body = Path(sys.argv[1])
tmp = body.with_suffix(".edited")
tmp.write_bytes(body.read_bytes() + b"- Saved by hand\n")
os.replace(tmp, body)
'''
real = os.replace
def save():
    subprocess.run([sys.executable, "-c", editor, str(body)], check=True, timeout=30)
def replace(src, target):
    is_backup = Path(target).name == ".backlog.md.bak"
    if is_backup and when == "before":
        save()
    real(src, target)
    if is_backup and when == "after":
        save()
os.replace = replace
backlog.main(["add", "Added by the command"])
"""


CHANGE_AFTER_STAGE = """import sys
sys.path.insert(0, sys.argv[1])
import backlog
real, changed = backlog._stage, False
def stage(path, payload, mode):
    global changed
    tmp = real(path, payload, mode)
    if path.name == backlog.NAME and not changed:
        changed = True
        if sys.argv[2] == "mode":
            path.chmod(0o600)
        else:
            other = path.with_name("same.md")
            other.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(other)
    return tmp
backlog._stage = stage
backlog.main(["add", "Added by the command"])
"""


FAIL_RENAME = """import errno, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import backlog
real = os.replace
def replace(src, target):
    if Path(target).name == sys.argv[2]:
        raise OSError(errno.EIO, os.strerror(errno.EIO), str(target))
    real(src, target)
os.replace = replace
backlog.main(["add", sys.argv[3]])
"""


class AfterReviewTest(Case):
    def test_11_a_hand_edit_saved_while_a_job_is_put_in_is_kept(self):
        add(self.project, "Kept job")
        done = self.inside(HAND, str(self.file), "once", "Added by the command")                         # the edit lands after the read, before the swap
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([job["title"] for _h, job in B.jobs(self.parsed())], ["Kept job", "Added by hand 1", "Added by the command"])
        backup = self.file.parent / ".backlog.md.bak"
        self.assertIn(b"- Added by hand 1\n", backup.read_bytes())                  # the copy is the bytes the swap replaced
        self.assertNotIn(b"Added by the command", backup.read_bytes())
        kept, before = backup.read_bytes(), self.file.read_bytes()
        done = self.inside(HAND, str(self.file), "always", "Never added")                       # it keeps changing: the write is given up
        self.assertEqual((done.returncode, done.stderr.count("\n")), (1, 1), done.stderr)
        self.assertIn("kept changing", done.stderr)
        self.assertTrue(self.file.read_bytes().startswith(before))
        self.assertNotIn(b"Never added", self.file.read_bytes())
        self.assertEqual(backup.read_bytes(), kept)                                 # the copy still holds the last swap's bytes

    def test_12_a_held_lock_is_waited_for_a_while_then_named(self):
        add(self.project, "Kept job")
        add(self.project, "Second")
        backup, lock = self.file.parent / ".backlog.md.bak", self.file.parent / ".backlog.md.lock"
        before, kept = self.file.read_bytes(), backup.read_bytes()
        script = "import sys\nsys.path.insert(0, sys.argv[1])\nimport backlog\nbacklog.LOCK_WAIT = 0.5\nbacklog.main(['add', 'Blocked'])\n"
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            started = time.monotonic()
            done = self.inside(script)
            waited = time.monotonic() - started
        self.assertEqual((done.returncode, done.stderr), (1, f"backlog: another write holds {lock}; nothing written\n"))
        self.assertGreaterEqual(waited, 0.5)
        self.assertEqual((self.file.read_bytes(), backup.read_bytes()), (before, kept))
        add(self.project, "After the holder")                                       # a lock no one holds is taken at once

    def test_13_the_check_before_writing_refuses_what_the_reader_would_not_find(self):
        self.file.write_text(DOC, encoding="utf-8")
        self.file.chmod(0o640)
        add(self.project, "Fine job")
        stamp = STAMP.search(self.file.read_bytes()).group(1).decode()
        self.assertTrue(stamp != "2026-11-26 09:30" and stamp.startswith(datetime.date.today().isoformat()), stamp)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o640)
        backup = self.file.parent / ".backlog.md.bak"
        before, kept = self.file.read_bytes(), backup.read_bytes()
        done = add(self.project, "Sharp", "--topic", "C#", ok=False)               # `### C#` is read as `C`
        self.assertEqual((done.returncode, done.stderr.count("\n")), (1, 1), done.stderr)
        self.assertIn("would not be read where it was put", done.stderr)
        self.assertEqual((self.file.read_bytes(), backup.read_bytes()), (before, kept))

    def test_14_a_file_over_the_readers_limit_is_said_and_an_unwritable_root_is_one_line(self):
        job = "- Old job {}\n  note: " + "x" * 200 + "\n"
        body = "# Backlog\n갱신 2026-11-26 09:30\n\n## Unassigned\n" + "".join(job.format(n) for n in range(MAX_BACKLOG_BYTES // 200))
        self.file.write_text(body, encoding="utf-8")
        done = add(self.project, "One more")
        self.assertIn("over the 1 MiB the panel reads", done.stdout)
        self.assertIn("One more", self.file.read_text(encoding="utf-8"))
        if os.geteuid() == 0:
            self.skipTest("root writes anywhere")
        blocked = self.home / "blocked" / ".agent_reports"
        blocked.mkdir(parents=True)
        blocked.chmod(0o555)
        self.addCleanup(blocked.chmod, 0o755)
        done = add(blocked.parent, "Nowhere", ok=False)
        self.assertEqual((done.returncode, done.stderr.count("\n")), (1, 1), done.stderr)
        self.assertIn("Permission denied", done.stderr)
        self.assertIn("nothing written", done.stderr)

    def test_15_a_hand_edit_on_either_side_of_the_backup_rename_stays(self):
        backup = self.file.with_name(".backlog.md.bak")
        old = DOC.encode("utf-8")
        for when in ("before", "after"):
            with self.subTest(when=when):
                self.file.write_bytes(old)
                backup.write_bytes(b"Older backup\n")
                done = self.inside(SAVE_AT_BACKUP, str(self.file), when)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(b"- Saved by hand\n", self.file.read_bytes())
                self.assertEqual(len(where(self.parsed(), "Added by the command")), 1)
                self.assertEqual(backup.read_bytes(), old)

    def test_16_a_truncated_file_is_backed_up_even_with_no_bytes(self):
        self.file.write_text(DOC, encoding="utf-8")
        add(self.project, "Before clearing")
        backup = self.file.with_name(".backlog.md.bak")
        self.assertEqual(backup.read_bytes(), DOC.encode("utf-8"))
        self.file.write_bytes(b"")
        done = add(self.project, "After clearing")
        self.assertTrue(done.stdout.startswith('Added "After clearing"'), done.stdout)
        self.assertEqual([job["title"] for _h, job in B.jobs(self.parsed())], ["After clearing"])
        self.assertEqual(backup.read_bytes(), b"")

    def test_17_a_late_mode_change_is_kept_and_a_late_symlink_is_refused(self):
        backup = self.file.with_name(".backlog.md.bak")
        old, kept = DOC.encode("utf-8"), b"Older backup\n"
        self.file.write_bytes(old)
        self.file.chmod(0o640)
        done = self.inside(CHANGE_AFTER_STAGE, "mode")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(len(where(self.parsed(), "Added by the command")), 1)
        self.assertEqual(backup.read_bytes(), old)

        self.file.write_bytes(old)
        backup.write_bytes(kept)
        done = self.inside(CHANGE_AFTER_STAGE, "symlink")
        self.assertEqual((done.returncode, done.stderr),
                         (1, f"backlog: {self.file} is not a regular file; nothing written\n"))
        self.assertTrue(self.file.is_symlink())
        self.assertEqual(self.file.read_bytes(), old)
        self.assertEqual(backup.read_bytes(), kept)

    def test_18_a_backup_failure_reports_the_addition_and_recovery_path(self):
        title = "Added with a backup failure"
        old, kept = DOC.encode("utf-8"), b"Older backup\n"
        for failure_at in ("directory", ".backlog.md.bak", "backlog.md"):
            with self.subTest(failure_at=failure_at), tempfile.TemporaryDirectory(dir=self.home) as scratch:
                project = Path(scratch)
                root = project / ".agent_reports"
                root.mkdir()
                body, backup = root / "backlog.md", root / ".backlog.md.bak"
                body.write_bytes(old)
                if failure_at == "directory":
                    backup.mkdir()
                    done = add(project, title, ok=False)
                    self.assertTrue(backup.is_dir())
                    backup.rmdir()
                else:
                    backup.write_bytes(kept)
                    done = self.inside(FAIL_RENAME, failure_at, title, cwd=project)
                    self.assertEqual(backup.read_bytes(), kept)

                staged = list(root.glob("..backlog.md.bak.*.tmp"))
                if failure_at == "backlog.md":
                    self.assertEqual((done.returncode, done.stdout, done.stderr.count("\n")), (1, "", 1), done.stderr)
                    self.assertTrue(done.stderr.endswith("; nothing written\n"), done.stderr)
                    self.assertEqual(body.read_bytes(), old)
                    self.assertEqual(staged, [])
                    continue

                self.assertEqual((done.returncode, done.stderr, done.stdout.count("\n")), (0, "", 1), done.stdout)
                self.assertTrue(done.stdout.startswith(f'Added "{title}" to {body}'), done.stdout)
                self.assertIn(f"backup {backup} was not updated", done.stdout)
                self.assertEqual(len(staged), 1)
                self.assertIn(f"Previous contents are in {staged[0]}.", done.stdout)
                self.assertEqual(staged[0].read_bytes(), old)
                saved = body.read_bytes()
                self.assertEqual(len(where(B.parse(saved.decode("utf-8").splitlines()), title)), 1)

                retry = add(project, title)
                self.assertIn("is already open", retry.stdout)
                self.assertIn("nothing added", retry.stdout)
                self.assertEqual(body.read_bytes(), saved)
                if failure_at == "directory":
                    self.assertFalse(backup.exists())
                else:
                    self.assertEqual(backup.read_bytes(), kept)
                self.assertEqual(list(root.glob("..backlog.md.bak.*.tmp")), staged)
                self.assertEqual(staged[0].read_bytes(), old)


class BlockOpsTest(Case):
    """close/state/note: one job block at a time, by exact title prefix, under the same
    lock·.bak·whole-swap write as `add`; bytes outside the block (and the `갱신` stamp) stay."""

    def op(self, *args):
        return subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", *args],
                              cwd=self.project, env=env(), capture_output=True, text=True, timeout=120)

    def doc(self, text=DOC):
        self.file.write_text(text, encoding="utf-8")
        return text.encode("utf-8")

    def test_close_moves_one_block_to_the_closed_record(self):
        old = self.doc()
        done = self.op("close", "Answer goes", "--text", "fixed by #1")
        self.assertEqual(done.returncode, 0, done.stderr)
        new = self.file.read_bytes()
        parsed = B.parse(new.decode("utf-8").splitlines())
        self.assertEqual([job["title"] for _h, job in B.jobs(parsed)],
                         ["Loose job", "Second answer job", "Board by topic", "Old loose one"])
        # Every other job's block survives byte for byte (the 11-28 accident shape).
        for block in ("- Loose job\n  kind: note\n", "- Second answer job\n  note: kept\n",
                      "- Board by topic\n", "- Old loose one\n"):
            self.assertIn(block, new.decode("utf-8"))
        closed = (self.file.parent / "backlog-closed.md").read_text(encoding="utf-8")
        self.assertIn("## 2026-11-29_sample-a\n", closed)
        self.assertIn("### 질문에 한 번 답하면 어디로 갔는지 안다\n", closed)
        self.assertIn("- Answer goes somewhere\n  date: 2026-11-27\n  kind: task\n", closed)
        self.assertRegex(closed, r"  closed: \d{4}-\d{2}-\d{2} fixed by #1\n")
        self.assertEqual(self.file.with_name(".backlog.md.bak").read_bytes(), old)

    def test_close_last_job_of_a_topic_removes_its_heading(self):
        self.doc()
        done = self.op("close", "Board by topic")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = self.file.read_text(encoding="utf-8")
        self.assertNotIn("### 패널에서 백로그를 주제로 본다", text)
        self.assertIn("### 질문에 한 번 답하면 어디로 갔는지 안다", text)
        closed = (self.file.parent / "backlog-closed.md").read_text(encoding="utf-8")
        self.assertIn("- Board by topic\n", closed)

    def test_state_and_note_numbering(self):
        self.doc("# Backlog\n갱신 2026-11-26 09:30\n\n## C\n"
                 "- Stateful job\n  state: discuss\n  note: kept\n"
                 "- Loose job\n  kind: task\n")
        done = self.op("state", "Stateful job", "ready", "--note", "next step written down")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = self.file.read_text(encoding="utf-8")
        self.assertIn("- Stateful job\n  state: ready\n  note: kept\n  note2: next step written down\n", text)
        done = self.op("note", "Loose job", "seen again on 12-13")
        self.assertEqual(done.returncode, 0, done.stderr)
        text = self.file.read_text(encoding="utf-8")
        self.assertIn("- Loose job\n  kind: task\n  note: seen again on 12-13\n", text)
        done = self.op("note", "Loose job", "and once more")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("  note2: and once more\n", self.file.read_text(encoding="utf-8"))
        # Field lines of the untouched job are all still there.
        self.assertEqual(self.file.read_text(encoding="utf-8").count("kind:"), 1)

    def test_no_match_and_ambiguous_prefix_write_nothing(self):
        old = self.doc()
        done = self.op("close", "No such job")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.file.read_bytes(), old)
        self.assertFalse(self.file.with_name(".backlog.md.bak").exists())
        self.doc("# Backlog\n갱신 2026-11-26 09:30\n\n## C\n- Same prefix one\n  kind: task\n"
                 "- Same prefix two\n  kind: fix\n")
        before = self.file.read_bytes()
        done = self.op("note", "Same prefix", "do not land")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Same prefix one", done.stderr + done.stdout)
        self.assertIn("Same prefix two", done.stderr + done.stdout)
        self.assertEqual(self.file.read_bytes(), before)

    def test_failed_closed_write_leaves_backlog_untouched(self):
        old = self.doc()
        (self.file.parent / "backlog-closed.md").mkdir()
        done = self.op("close", "Board by topic")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.file.read_bytes(), old)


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
