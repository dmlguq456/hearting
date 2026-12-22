"""The Claude transcript is read once, then only where it grew, with the answer of a full read.

Every case compares the long-lived reader (its cache kept between steps) with a reader that
starts from nothing on the same file, on every field and in order. Temp files only.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import builtins
import dataclasses
import io
import json
import tempfile
import tracemalloc
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))
from fleet.collectors import claude  # noqa: E402


def raw(row):
    return (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")


def call(tid, second, kind="deep"):
    return raw({"type": "assistant", "timestamp": "2026-12-22T05:00:%02dZ" % second,
                "message": {"content": [{"type": "tool_use", "id": tid, "name": "Agent",
                                         "input": {"subagent_type": kind}}]}})


def result(tid, second, content="done"):
    return raw({"type": "user", "timestamp": "2026-12-22T05:10:%02dZ" % second,
                "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                         "content": content}]}})


def ack(tid, agent, second):
    return result(tid, second, "Async agent launched successfully. agentId: %s" % agent)


def stopped(agent, second):
    return raw({"type": "user", "timestamp": "2026-12-22T05:20:%02dZ" % second,
                "message": {"content": "<task-notification><task-id>%s</task-id>" % agent}})


def text(size=3000):
    return raw({"type": "assistant", "message": {"content": [{"type": "text", "text": "🙂" + "x" * size}]}})


def title(value):
    return raw({"type": "ai-title", "aiTitle": value})


class CountingFile(io.FileIO):
    """What really came from the file, under the buffer ``open`` puts on top."""
    taken = 0

    def readinto(self, buffer):
        count = super().readinto(buffer)
        CountingFile.taken += count or 0
        return count

    def readall(self):
        data = super().readall()
        CountingFile.taken += len(data)
        return data


class TailFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "sess.jsonl")
        for cache in (claude._SUBAGENT_CACHE, claude._SUBAGENT_BUDGET_CACHE, claude._TITLE_CACHE):
            cache.clear()
            self.addCleanup(cache.clear)

    def put(self, *lines, mode="wb"):
        with open(self.path, mode) as handle:
            handle.write(b"".join(lines))

    def add(self, *lines):
        self.put(*lines, mode="ab")

    def overwrite(self, old, new):
        """In place: same inode, same size."""
        self.assertEqual(len(old), len(new))
        with open(self.path, "r+b") as handle:
            data = handle.read()
            self.assertEqual(data.count(old), 1)
            handle.seek(data.index(old))
            handle.write(new)

    def sub_agent(self, tid, model, effort):
        folder = os.path.join(self.path[:-len(".jsonl")], "subagents")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "agent-%s.meta.json" % tid), "w", encoding="utf-8") as handle:
            json.dump({"toolUseId": tid, "model": "alias"}, handle)
        with open(os.path.join(folder, "agent-%s.jsonl" % tid), "ab") as handle:
            handle.write(raw({"type": "assistant", "effort": effort, "message": {"model": model}}))

    def answers(self):
        subs = claude._tail_subagents(self.path)
        return [dataclasses.asdict(sub) for sub in subs], claude._tail_ai_title(self.path)

    def check(self):
        """The kept reader's answer, proven equal to a reader that starts from nothing."""
        kept = self.answers()
        with mock.patch.object(claude, "_SUBAGENT_CACHE", {}), \
                mock.patch.object(claude, "_SUBAGENT_BUDGET_CACHE", {}), \
                mock.patch.object(claude, "_TITLE_CACHE", {}):
            fresh = self.answers()
        self.assertEqual(kept, fresh)
        return kept

    def read_bytes(self, reader):
        """How many bytes of the transcript one call takes from the file."""
        real = builtins.open

        def counted(file, mode="r", *args, **kwargs):
            if file == self.path and mode == "rb":
                return io.BufferedReader(CountingFile(file, "rb"))
            return real(file, mode, *args, **kwargs)

        CountingFile.taken = 0
        with mock.patch.object(builtins, "open", counted):
            reader(self.path)
        return CountingFile.taken


class IncrementalAnswerTest(TailFixture):
    def test_appended_lines_give_the_full_read_answer_in_every_field(self):
        self.put(title("first"), call("a", 1), text(), call("b", 2, "light"), ack("b", "ag-b", 3))
        self.sub_agent("a", "model-a", "high")
        rows, name = self.check()
        self.assertEqual([(row["agent_type"], row["active"]) for row in rows], [("light", True), ("deep", True)])
        self.assertEqual((name, rows[1]["model"], rows[1]["effort"]), ("first", "model-a", "high"))
        # The answers to calls of an earlier read, a call that started before both, a new title.
        for lines in ([result("a", 4)], [text(20000)], [call("c", 0), call("d", 2)],
                      [stopped("ag-b", 5), title("second")], [result("c", 6), result("d", 7)]):
            self.add(*lines)
            self.sub_agent("a", "model-a2", "low")       # its own transcript moves on too
            rows, name = self.check()
        self.assertEqual([row["active"] for row in rows], [False] * 4)
        self.assertTrue(all(row["ended_at"] for row in rows))
        self.assertEqual([row["started_at"] for row in rows],
                         sorted((row["started_at"] for row in rows), reverse=True))
        self.assertEqual((name, rows[2]["model"], rows[2]["effort"]), ("second", "model-a2", "low"))

    def test_a_caller_that_relabels_its_rows_does_not_change_the_next_answer(self):
        self.put(call("a", 1))
        claude._tail_subagents(self.path)[0].source = "relabelled"
        self.add(text())
        self.assertEqual(self.check()[0][0]["source"], "claude-sidechain")

    def test_a_replaced_file_is_read_from_the_start(self):
        self.put(title("old"), call("a", 1), text())
        self.check()
        os.rename(self.path, self.path + ".old")
        self.put(title("old"), call("b", 1, "light"), text(), text(), text())
        rows, _name = self.check()
        self.assertEqual([row["agent_type"] for row in rows], ["light"])

    def test_a_replaced_file_with_the_same_end_is_told_by_its_inode(self):
        self.put(title("name-1"), call("a", 1), text(20000))
        self.check()
        os.rename(self.path, self.path + ".old")
        self.put(title("name-2"), call("a", 1, "wide"), text(20000), text())
        rows, name = self.check()
        self.assertEqual((rows[0]["agent_type"], name), ("wide", "name-2"))

    def test_a_shrunk_file_is_read_from_the_start(self):
        self.put(title("old"), call("a", 1), text(), call("b", 2), title("new"))
        self.check()
        self.put(title("old"), call("a", 1))             # truncated in place
        rows, name = self.check()
        self.assertEqual((len(rows), name), (1, "old"))

    def test_a_shrunk_file_that_grew_past_the_old_offset_is_read_from_the_start(self):
        self.put(title("old"), call("a", 1), text())
        self.check()
        self.put(call("b", 2, "light"), *[text() for _ in range(5)])
        rows, name = self.check()
        self.assertEqual(([row["agent_type"] for row in rows], name), (["light"], None))

    def test_a_same_size_overwrite_is_read_from_the_start(self):
        self.put(title("name-1"), call("a", 1), text(20000))    # changed far before the offset
        self.check()
        before = os.stat(self.path)
        self.overwrite(b'"deep"', b'"wide"')
        self.overwrite(b'"name-1"', b'"name-2"')
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        rows, name = self.check()
        self.assertEqual((rows[0]["agent_type"], name), ("wide", "name-2"))

    def test_other_bytes_just_before_the_offset_are_read_from_the_start(self):
        self.put(text(), title("name-1"), call("a", 1))
        self.check()
        self.overwrite(b'"deep"', b'"wide"')
        self.overwrite(b'"name-1"', b'"name-2"')
        self.add(text())                                 # grew, so only those bytes tell
        rows, name = self.check()
        self.assertEqual((rows[0]["agent_type"], name), ("wide", "name-2"))

    def test_an_unfinished_last_line_waits_for_its_end(self):
        line, name_line = call("b", 2, "이어짐"), title("끝난 제목")
        self.put(title("first"), call("a", 1))
        for data in (line, name_line):
            half = len(data) // 2
            self.add(data[:half])
            rows, _name = self.check()
            count = len(rows)
            self.add(data[half:-1])                      # whole JSON, still no newline
            self.assertEqual(len(self.check()[0]), count)
            self.add(data[-1:])
            rows, name = self.check()
        self.assertEqual(([row["agent_type"] for row in rows], name), (["이어짐", "deep"], "끝난 제목"))

    def test_a_file_that_starts_with_an_unfinished_line(self):
        line = call("a", 1)
        self.put(line[:20])
        self.assertEqual(self.check(), ([], None))
        self.add(line[20:])
        self.assertEqual(len(self.check()[0]), 1)

    def test_the_read_after_a_failed_one_misses_nothing(self):
        self.put(call("a", 1), call("b", 2))
        self.check()
        self.add(result("a", 3), result("b", 4))
        real, fed = claude._SubagentPairs.feed, []

        def failing(pairs, line):
            real(pairs, line)
            fed.append(line)
            raise OSError("read error")

        with mock.patch.object(claude._SubagentPairs, "feed", failing):
            self.assertIsNone(claude._tail_subagents(self.path))
        self.assertEqual(len(fed), 1)
        self.assertEqual([row["active"] for row in self.check()[0]], [False, False])


class BoundedScanTest(TailFixture):
    def test_a_bounded_scan_and_the_full_read_do_not_answer_for_each_other(self):
        self.put(call("old", 1), *[text() for _ in range(10)], call("new", 2, "light"))
        for _ in range(2):                               # either one first, unchanged or grown
            self.assertEqual(len(claude._tail_subagents(self.path)), 2)
            bounded = claude._tail_subagents(self.path, max_scan=9000)
            self.assertEqual([sub.agent_type for sub in bounded], ["light"])
            self.assertEqual(len(claude._tail_subagents(self.path)), 2)
            self.add(text(100))
        self.assertEqual(len(self.check()[0]), 2)

    def test_rows_without_a_time_keep_the_bounded_order(self):
        """An attempt stream has no timestamps: the newest window's calls stay first."""
        untimed = [raw({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tid, "name": "Agent", "input": {"subagent_type": tid}}]}})
            for tid in ("a", "b", "c")]
        self.put(untimed[0], untimed[1], text(9000), untimed[2])
        bounded = claude._tail_subagents(self.path, max_scan=8 << 20)
        self.assertEqual([sub.agent_type for sub in bounded], ["c", "a", "b"])


class ReadAmountTest(TailFixture):
    def test_one_appended_line_reads_only_what_was_appended(self):
        # No title: the title reader has to cover the whole file once as well.
        self.put(call("a", 1), *[text() for _ in range(700)])
        size = os.path.getsize(self.path)
        self.assertGreater(size, 2_000_000)
        for reader in (claude._tail_subagents, claude._tail_ai_title):
            with self.subTest(reader=reader.__name__):
                self.assertGreaterEqual(self.read_bytes(reader), size)
                self.assertEqual(self.read_bytes(reader), 0, "unchanged: not opened")
                line = text(500)
                self.add(line)
                self.assertLessEqual(self.read_bytes(reader), len(line) + claude._TAIL_BOUNDARY_BYTES)

    def test_peak_memory_does_not_follow_the_file_size(self):
        with open(self.path, "wb") as handle:
            handle.write(call("a", 1))
            for _ in range(7000):
                handle.write(text())
        self.assertGreater(os.path.getsize(self.path), 20_000_000)
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(self.answers()[1], None)
        self.assertLess(tracemalloc.get_traced_memory()[1], 2_000_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
