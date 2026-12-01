"""12-01 (11-28 night: a session moving three closed jobs replaced their `kind:`/`date:`/`area:`/`state:`/`source:` strings across the
whole `backlog.md`; the file is outside version control and there was no copy to restore): `utilities/backlog_write.py`, the one writer.

1. One reading: its job blocks are the jobs `utilities/backlog_items.py` counts, on a written document and on random ones.
2. Item-unit writes: `add` at the end of a topic (a new topic or campaign when missing), `note` (the file's own `noteN` numbering, `--set`
   of one line), `close` (the whole block appended to `backlog-closed.md` with `closed:`, the topic heading leaving with its last job).
   Every other job stays byte for byte, and the closed record only grows at its end.
3. A copy before every write in `.backlog-snapshots/`, the newest `KEEP` kept; copying it back restores the document byte for byte.
4. Interruption: a close stopped between the two files, run again, neither duplicates nor loses the job; a write stopped before its rename
   leaves the old file and no temporary file; an `add` run again writes nothing.
5. Concurrency: parallel processes adding and closing lose nothing; a hand edit that lands while a command works is kept; a held lock
   answers exit 3.
6. The incident replayed on a synthetic document: the writer's close keeps every other job's lines, and the copy restores the damage
   a whole-file replacement would have done.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import datetime
import fcntl
import io
import multiprocessing
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import backlog_items  # noqa: E402
import backlog_write as W  # noqa: E402

NOW = datetime.datetime(2026, 12, 1, 10, 30)
SAMPLE = """# Sample backlog
갱신 2026-11-30 09:00

## 2026-11-02_sample
### 질문에 한 번 답하면 어디로 갔는지 안다
- Sample answered question shows its target
  date: 2026-11-27
  kind: task
  area: Questions
  state: ready
  source: the person, while answering

- Sample delivery receipt is kept
  date: 2026-11-28
  kind: fix
  area: Questions
  state: discuss
  source: supervisor
  note: [11-28] first seen

### 세션 재개가 단계를 잃지 않는다
- Sample resume keeps its stage
  date: 2026-11-26
  kind: fix
  area: Routing
  state: ready
  source: the person

## Unassigned
- Sample loose job
  date: 2026-11-20
  kind: note
  area: Docs
  state: waiting
  source: a session
"""


def _shape(text):
    return W._shape(text.splitlines(keepends=True))


def _counts(text):
    return backlog_items.counts(backlog_items.parse(text.splitlines(), detail=False))


def _adder(root, index, barrier):
    barrier.wait()
    W.add(Path(root), "2026-11-02_sample", "질문에 한 번 답하면 어디로 갔는지 안다",
          f"- Parallel job {index}\n  date: 2026-12-01\n  kind: task\n  area: Questions\n  state: ready\n  source: test")


def _closer(root, title, barrier):
    barrier.wait()
    W.close(Path(root), title, "PR #0 (sample)", "2026-12-01")


class BacklogWriteTest(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="bw-")
        self.root = Path(self.scratch.name) / ".agent_reports"
        self.root.mkdir()
        self.open = self.root / "backlog.md"
        self.closed = self.root / "backlog-closed.md"
        self.open.write_text(SAMPLE, encoding="utf-8")
        os.chmod(self.open, 0o664)

    def tearDown(self):
        self.scratch.cleanup()

    def copies(self, name="backlog.md"):
        folder = self.root / W.SNAPSHOT_DIR
        return sorted(path for path in folder.iterdir() if path.name.endswith("." + name)) if folder.is_dir() else []

    # 1 ------------------------------------------------------------------------------------------------- one reading
    def test_blocks_are_the_jobs_backlog_items_counts(self):
        def check(text):
            lines = text.splitlines(keepends=True)
            parsed = backlog_items.parse(text.splitlines(), detail=False)
            self.assertEqual([block["title"] for block in W.blocks(lines)],
                             [job["title"].strip() for _heading, job in backlog_items.jobs(parsed)], text)
            self.assertEqual([(block["campaign"], block["topic"]) for block in W.blocks(lines)],
                             [(" ".join(heading.split()), job["topic"]) for heading, job in backlog_items.jobs(parsed)], text)
        check(SAMPLE)
        check("- before any heading\n## C\n```\n- fenced\n```\n- after fence\n  kind: fix\n### T\n- topical\n   ### three spaces\n- x\n"
              "####  not a topic\n- y\ntext at left edge\n  indented, no job\n~~~~\n- open fence to the end\n")
        pieces = ["## A", "## B ##", "### T1", " ### T2", "    ### no", "#### no", "- job a", "- job b", "-no", "* no", "  kind: fix",
                  "  note: n", "", "```", "~~~", "````", "text", "\t- tab", "- - -", "갱신 2026-11-30 09:00"]
        generator = random.Random(1201)
        for _ in range(400):
            check("\n".join(generator.choice(pieces) for _ in range(generator.randint(0, 30))) + "\n")

    # 2 ------------------------------------------------------------------------------------------------- item-unit writes
    def test_add_lands_at_the_end_of_its_topic_and_keeps_every_other_job(self):
        before = SAMPLE
        result = W.add(self.root, "2026-11-02_sample", "질문에 한 번 답하면 어디로 갔는지 안다",
                       "- Sample new job\n  date: 2026-12-01\n  kind: task\n", now=NOW)
        self.assertTrue(result["written"])
        after = self.open.read_text(encoding="utf-8")
        self.assertIn("갱신 2026-12-01 10:30\n", after)
        shape = _shape(after)
        self.assertEqual([item[2][0] for item in shape[:3]],
                         ["- Sample answered question shows its target", "- Sample delivery receipt is kept", "- Sample new job"])
        self.assertEqual([item for item in shape if item[2][0] != "- Sample new job"], _shape(before))
        self.assertIn("  note: [11-28] first seen\n\n- Sample new job\n  date: 2026-12-01\n  kind: task\n\n### 세션 재개가", after)
        self.assertEqual(oct(self.open.stat().st_mode & 0o777), "0o664")
        # the copy is the file as it was
        self.assertEqual(self.copies()[-1].read_text(encoding="utf-8"), before)
        # again: already there, nothing written, no new copy
        again = W.add(self.root, "2026-11-02_sample", "질문에 한 번 답하면 어디로 갔는지 안다",
                      "- Sample new job\n  date: 2026-12-01\n  kind: task\n", now=NOW)
        self.assertFalse(again["written"])
        self.assertEqual(self.open.read_text(encoding="utf-8"), after)
        self.assertEqual(len(self.copies()), 1)

    def test_add_makes_a_missing_topic_campaign_or_file(self):
        W.add(self.root, "2026-11-02_sample", "새 결과", "- Sample topic job\n  kind: task", now=NOW)
        W.add(self.root, "2026-12-01_new", "다른 결과", "- Sample campaign job\n  kind: fix", now=NOW)
        W.add(self.root, "Unassigned", None, "- Sample loose two\n  kind: note", now=NOW)
        text = self.open.read_text(encoding="utf-8")
        self.assertIn("  source: the person\n\n### 새 결과\n\n- Sample topic job\n  kind: task\n\n## Unassigned", text)
        self.assertTrue(text.endswith("## 2026-12-01_new\n\n### 다른 결과\n\n- Sample campaign job\n  kind: fix\n"))
        self.assertIn("  source: a session\n\n- Sample loose two\n  kind: note\n\n## 2026-12-01_new", text)
        counted = _counts(text)
        self.assertEqual((counted["topics"], counted["total"], counted["no_topic"]), (4, 7, 2))
        fresh = Path(self.scratch.name) / "fresh"
        fresh.mkdir()
        W.add(fresh, "Unassigned", "첫 결과", "- First job\n  kind: task", now=NOW)
        self.assertEqual((fresh / "backlog.md").read_text(encoding="utf-8"),
                         "# Backlog\n\n갱신 2026-12-01 10:30\n\n## Unassigned\n\n### 첫 결과\n\n- First job\n  kind: task\n")

    def test_note_numbers_lines_and_sets_one_line(self):
        W.note(self.root, "Sample delivery receipt", "[12-01] seen again — source test", [("state", "ready")], now=NOW)
        W.note(self.root, "Sample delivery receipt", "[12-01] third", [], now=NOW)
        W.note(self.root, "Sample resume keeps its stage", "[12-01] first note", [("priority", "1")], now=NOW)
        text = self.open.read_text(encoding="utf-8")
        self.assertIn("  state: ready\n  source: supervisor\n  note: [11-28] first seen\n  note2: [12-01] seen again — source test\n"
                      "  note3: [12-01] third\n\n### 세션", text)
        self.assertIn("  source: the person\n  priority: 1\n  note: [12-01] first note\n\n## Unassigned", text)
        self.assertEqual(_shape(text)[0], _shape(SAMPLE)[0])
        self.assertEqual(_shape(text)[3], _shape(SAMPLE)[3])
        self.open.write_text(SAMPLE.replace("  state: waiting\n", "  state: waiting\n  state: ready\n"), encoding="utf-8")
        with self.assertRaises(W.BacklogWriteError) as caught:
            W.note(self.root, "Sample loose job", None, [("state", "ready")])
        self.assertEqual(caught.exception.code, 2)
        with self.assertRaises(W.BacklogWriteError):
            W.note(self.root, "Sample", "ambiguous prefix", [])

    def test_close_moves_the_whole_block_and_the_last_job_takes_its_topic(self):
        self.closed.write_text("# Closed\n\n## 2026-11-02_sample\n### 세션 재개가 단계를 잃지 않는다\n- Older closed job\n  closed: 2026-11-29 PR #1\n",
                               encoding="utf-8")
        closed_before = self.closed.read_bytes()
        W.close(self.root, "Sample delivery receipt is kept", "PR #2 merged", "2026-12-01", now=NOW)
        text = self.open.read_text(encoding="utf-8")
        self.assertNotIn("Sample delivery receipt", text)
        self.assertIn("### 질문에 한 번 답하면 어디로 갔는지 안다\n- Sample answered question", text)
        record = self.closed.read_bytes()
        self.assertTrue(record.startswith(closed_before))
        self.assertEqual(record[len(closed_before):].decode("utf-8"),
                         "\n### 질문에 한 번 답하면 어디로 갔는지 안다\n\n- Sample delivery receipt is kept\n  date: 2026-11-28\n  kind: fix\n"
                         "  area: Questions\n  state: discuss\n  source: supervisor\n  note: [11-28] first seen\n"
                         "  closed: 2026-12-01 PR #2 merged\n")
        # the topic's last job: its heading leaves the open file; the closed record already ends under the same topic
        W.close(self.root, "Sample resume keeps", "PR #3 merged", "2026-12-01", now=NOW)
        text = self.open.read_text(encoding="utf-8")
        self.assertNotIn("세션 재개가", text)
        self.assertEqual(_counts(text)["topics"], 1)
        self.assertTrue(self.closed.read_text(encoding="utf-8").endswith(
            "\n### 세션 재개가 단계를 잃지 않는다\n\n- Sample resume keeps its stage\n  date: 2026-11-26\n  kind: fix\n  area: Routing\n"
            "  state: ready\n  source: the person\n  closed: 2026-12-01 PR #3 merged\n"))
        self.assertEqual([item[2][0] for item in _shape(text)], ["- Sample answered question shows its target", "- Sample loose job"])
        self.assertEqual(_shape(text)[0], _shape(SAMPLE)[0])
        self.assertEqual(len(self.copies("backlog-closed.md")), 2)
        self.assertEqual(self.copies("backlog-closed.md")[0].read_bytes(), closed_before)
        # a closed record that does not exist yet starts with a head
        self.closed.unlink()
        W.close(self.root, "Sample loose job", "decided: not needed", "2026-12-01", now=NOW)
        self.assertEqual(self.closed.read_text(encoding="utf-8"),
                         "".join(W.CLOSED_HEAD) + "## Unassigned\n\n- Sample loose job\n  date: 2026-11-20\n  kind: note\n  area: Docs\n"
                         "  state: waiting\n  source: a session\n  closed: 2026-12-01 decided: not needed\n")

    # 3 ------------------------------------------------------------------------------------------------- copies
    def test_copies_restore_and_are_bounded(self):
        with mock.patch.object(W, "KEEP", 3):
            for index in range(5):
                W.note(self.root, "Sample loose job", f"[12-01] step {index}", [], now=NOW)
        copies = self.copies()
        self.assertEqual(len(copies), 3)
        self.assertIn("note4: [12-01] step 3", copies[-1].read_text(encoding="utf-8"))
        self.assertNotIn("step 4", copies[-1].read_text(encoding="utf-8"))
        # unchanged since the newest copy: no second copy of the same bytes
        self.assertIsNotNone(W.snapshot(self.root, "backlog.md"))
        self.assertIsNone(W.snapshot(self.root, "backlog.md"))
        # restoring is copying back
        damaged = self.open.read_text(encoding="utf-8").replace("  kind: fix\n", "")
        self.open.write_text(damaged, encoding="utf-8")
        self.open.write_bytes(self.copies()[-1].read_bytes())
        self.assertEqual(_counts(self.open.read_text(encoding="utf-8"))["fix"], 2)
        self.assertFalse([path for path in (self.root / W.SNAPSHOT_DIR).iterdir() if path.name.startswith(".copy.")])
        # the folder keeps itself out of version control (and out of a cycle's payload)
        self.assertEqual((self.root / W.SNAPSHOT_DIR / ".gitignore").read_text(encoding="utf-8"), "*\n")

    def test_cli(self):
        block = Path(self.scratch.name) / "job.txt"
        block.write_text("- Sample cli job\n  kind: task\n  state: ready\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(W.main(["--root", str(self.root), "add", "--campaign", "Unassigned", "--block-file", str(block)]), 0)
            self.assertEqual(W.main(["--root", str(self.root), "note", "Sample cli", "--set", "state=waiting"]), 0)
            self.assertEqual(W.main(["--root", str(self.root), "close", "Sample cli job", "PR #4", "--date", "2026-12-01"]), 0)
            self.assertEqual(W.main(["--root", str(self.root), "close", "Sample cli job", "PR #4", "--date", "2026-12-01"]), 0)
            self.assertEqual(W.main(["--root", str(self.root), "snapshot"]), 0)
        said = out.getvalue()
        self.assertIn("add 'Sample cli job': written · topics 2 · items 5", said)
        self.assertIn("close 'Sample cli job': already there; nothing written", said)
        self.assertIn("copy before the write:", said)
        self.assertIn("  state: waiting\n  closed: 2026-12-01 PR #4\n", self.closed.read_text(encoding="utf-8"))
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            self.assertEqual(W.main(["--root", str(self.root), "note", "No such job", "x"]), 2)
            self.assertEqual(W.main(["--root", str(self.root), "note", "Sample loose job", "--set", "colour=red"]), 2)
            self.assertEqual(W.main(["--root", str(self.root), "close", "Sample loose job", "x", "--date", "2026-13-01"]), 2)
        self.assertIn("no job titled 'No such job'", error.getvalue())
        with contextlib.redirect_stderr(error):
            self.assertEqual(W.main(["--root", str(self.root / "missing"), "snapshot"]), 2)
        self.assertIn("no artifact root at", error.getvalue())

    # 4 ------------------------------------------------------------------------------------------------- interruption
    def test_close_stopped_between_the_two_files_finishes_on_the_next_run(self):
        real = W._replace

        def stop_at_open(path, data, expected):
            if path.name == W.OPEN_NAME:
                raise KeyboardInterrupt("stopped")
            return real(path, data, expected)
        with mock.patch.object(W, "_replace", stop_at_open), self.assertRaises(KeyboardInterrupt):
            W.close(self.root, "Sample delivery receipt is kept", "PR #2", "2026-12-01", now=NOW)
        self.assertIn("Sample delivery receipt", self.open.read_text(encoding="utf-8"))
        self.assertEqual(self.open.read_text(encoding="utf-8"), SAMPLE)
        record = self.closed.read_text(encoding="utf-8")
        self.assertEqual(record.count("- Sample delivery receipt is kept"), 1)
        W.close(self.root, "Sample delivery receipt is kept", "PR #2", "2026-12-01", now=NOW)
        self.assertEqual(self.closed.read_text(encoding="utf-8"), record)
        self.assertNotIn("Sample delivery receipt", self.open.read_text(encoding="utf-8"))
        self.assertFalse(W.close(self.root, "Sample delivery receipt is kept", "PR #2", "2026-12-01", now=NOW)["written"])

    def test_write_stopped_before_its_rename_leaves_the_old_file(self):
        with mock.patch.object(W.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            W.note(self.root, "Sample loose job", "[12-01] lost", [], now=NOW)
        self.assertEqual(self.open.read_text(encoding="utf-8"), SAMPLE)
        self.assertEqual([path.name for path in self.root.iterdir() if path.name.endswith(".tmp")], [])
        # a writer killed outright leaves its temporary file; the next write clears it (and a copy the hook began long ago)
        (self.root / ".backlog.md.killed.tmp").write_text("half", encoding="utf-8")
        stale = self.root / W.SNAPSHOT_DIR / ".copy.killed"
        stale.write_text("half", encoding="utf-8")
        os.utime(stale, (1, 1))
        fresh = self.root / W.SNAPSHOT_DIR / ".copy.running"
        fresh.write_text("half", encoding="utf-8")
        (self.root / "notes.tmp").write_text("someone else's", encoding="utf-8")
        W.note(self.root, "Sample loose job", "[12-01] kept", [], now=NOW)
        self.assertEqual(sorted(path.name for path in self.root.iterdir() if path.name.endswith(".tmp")), ["notes.tmp"])
        self.assertEqual((stale.exists(), fresh.exists()), (False, True))

    # 5 ------------------------------------------------------------------------------------------------- concurrency
    def test_parallel_writers_lose_nothing(self):
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(10)
        workers = [context.Process(target=_adder, args=(str(self.root), index, barrier)) for index in range(8)]
        workers += [context.Process(target=_closer, args=(str(self.root), title, barrier))
                    for title in ("Sample resume keeps its stage", "Sample loose job")]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(60)
        self.assertEqual([worker.exitcode for worker in workers], [0] * 10)
        text = self.open.read_text(encoding="utf-8")
        titles = [item[2][0] for item in _shape(text)]
        self.assertEqual(sorted(title for title in titles if "Parallel" in title), sorted(f"- Parallel job {i}" for i in range(8)))
        self.assertNotIn("- Sample resume keeps its stage", titles)
        self.assertNotIn("- Sample loose job", titles)
        record = self.closed.read_text(encoding="utf-8")
        self.assertEqual((record.count("- Sample resume keeps its stage"), record.count("- Sample loose job")), (1, 1))
        self.assertEqual(_counts(text)["total"], 10)

    def test_a_hand_edit_during_a_write_is_kept(self):
        real = W._read
        edits = []

        def read_then_edit(path):
            found = real(path)
            if path.name == W.OPEN_NAME and not edits:
                edits.append(path)
                path.write_text(path.read_text(encoding="utf-8").replace("  source: a session\n",
                                                                       "  source: a session\n  note: [12-01] by hand\n"),
                                encoding="utf-8")
            return found
        with mock.patch.object(W, "_read", read_then_edit):
            W.note(self.root, "Sample answered question", "[12-01] by the writer", [], now=NOW)
        text = self.open.read_text(encoding="utf-8")
        self.assertIn("  note: [12-01] by hand\n", text)
        self.assertIn("  note: [12-01] by the writer\n", text)

    def test_a_held_lock_answers_three(self):
        folder = self.root / W.SNAPSHOT_DIR
        folder.mkdir()
        with open(folder / ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            error = io.StringIO()
            with mock.patch.object(W, "LOCK_WAIT_SECONDS", 0.2), contextlib.redirect_stderr(error):
                self.assertEqual(W.main(["--root", str(self.root), "note", "Sample loose job", "x"]), 3)
        self.assertIn("another backlog write holds", error.getvalue())
        self.assertEqual(self.open.read_text(encoding="utf-8"), SAMPLE)

    # 6 ------------------------------------------------------------------------------------------------- the incident, replayed
    def test_close_keeps_every_other_jobs_lines_where_a_text_replacement_did_not(self):
        fields = ("kind", "date", "area", "state", "source")

        def field_lines(text):
            return {name: sum(1 for line in text.splitlines() if line.startswith(f"  {name}: ")) for name in fields}
        W.close(self.root, "Sample delivery receipt is kept", "PR #2", "2026-12-01", now=NOW)
        after = self.open.read_text(encoding="utf-8")
        self.assertEqual(field_lines(after), {name: 3 for name in fields})
        # what the 11-28 session did instead: the closed job's lines replaced across the file
        damaged = after
        for line in ("  kind: fix\n", "  area: Questions\n", "  state: discuss\n", "  date: 2026-11-28\n", "  source: supervisor\n"):
            damaged = damaged.replace(line, "")
        self.open.write_text(damaged, encoding="utf-8")
        self.assertLess(field_lines(damaged)["kind"], 3)
        # an edit tool's write goes through hooks/core-write-guard.py, which keeps the file as it was just before; restoring is
        # copying that copy back
        self.open.write_text(after, encoding="utf-8")
        self.assertIsNotNone(W.snapshot_before_edit(str(self.open)))
        self.open.write_text(damaged, encoding="utf-8")
        self.open.write_bytes(self.copies()[-1].read_bytes())
        self.assertEqual(self.open.read_text(encoding="utf-8"), after)
        self.assertEqual(field_lines(self.open.read_text(encoding="utf-8")), {name: 3 for name in fields})
        # a file of that name outside an artifact root gets no copy
        elsewhere = Path(self.scratch.name) / "docs"
        elsewhere.mkdir()
        (elsewhere / "backlog.md").write_text("notes\n", encoding="utf-8")
        self.assertIsNone(W.snapshot_before_edit(str(elsewhere / "backlog.md")))
        self.assertFalse((elsewhere / W.SNAPSHOT_DIR).exists())


if __name__ == "__main__":
    unittest.main()
