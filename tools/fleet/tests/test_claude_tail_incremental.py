"""The Claude transcript is read once, then only where it grew, with the answer of a full read.

Every case compares the long-lived reader (its cache kept between steps) and a new process that
goes on from the position an earlier one kept on disk with a reader that starts from nothing on
the same file, on every field and in order. Temp files only.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import builtins
import dataclasses
import io
import json
import tempfile
import time
import tracemalloc
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))
from fleet.collectors import claude, parse_cache  # noqa: E402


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
    keep_bytes = 0                                       # every read leaves its position

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "sess.jsonl")
        self.kept_folder = os.path.join(tmp.name, "cache", "hearting", "fleet-parses")
        for patch in (mock.patch.dict(os.environ, {"XDG_CACHE_HOME": os.path.join(tmp.name, "cache")}),
                      mock.patch.object(claude, "_SUBAGENT_KEEP_BYTES", self.keep_bytes)):
            patch.start()
            self.addCleanup(patch.stop)
        for cache in (claude._SUBAGENT_CACHE, claude._SUBAGENT_BUDGET_CACHE):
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
        return [dataclasses.asdict(sub) for sub in subs]

    def new_process(self):
        """Nothing in memory; what an earlier reader kept on disk is still there."""
        with mock.patch.object(claude, "_SUBAGENT_CACHE", {}), \
                mock.patch.object(claude, "_SUBAGENT_BUDGET_CACHE", {}):
            return self.answers()

    def check(self):
        """The kept readers' answers, proven equal to a reader that starts from nothing."""
        resumed = self.new_process()                     # from the position the last check kept
        kept = self.answers()
        with mock.patch.object(claude, "_kept_subagents", return_value=None), \
                mock.patch.object(claude, "_keep_subagents"):
            fresh = self.new_process()
        self.assertEqual(kept, fresh)
        self.assertEqual(resumed, fresh)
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
        rows = self.check()
        self.assertEqual([(row["agent_type"], row["active"]) for row in rows], [("light", True), ("deep", True)])
        self.assertEqual((rows[1]["model"], rows[1]["effort"]), ("model-a", "high"))
        # The answers to calls of an earlier read, a call that started before both, a new title.
        for lines in ([result("a", 4)], [text(20000)], [call("c", 0), call("d", 2)],
                      [stopped("ag-b", 5), title("second")], [result("c", 6), result("d", 7)]):
            self.add(*lines)
            self.sub_agent("a", "model-a2", "low")       # its own transcript moves on too
            rows = self.check()
        self.assertEqual([row["active"] for row in rows], [False] * 4)
        self.assertTrue(all(row["ended_at"] for row in rows))
        self.assertEqual([row["started_at"] for row in rows],
                         sorted((row["started_at"] for row in rows), reverse=True))
        self.assertEqual((rows[2]["model"], rows[2]["effort"]), ("model-a2", "low"))

    def test_a_caller_that_relabels_its_rows_does_not_change_the_next_answer(self):
        self.put(call("a", 1))
        claude._tail_subagents(self.path)[0].source = "relabelled"
        self.add(text())
        self.assertEqual(self.check()[0]["source"], "claude-sidechain")

    def test_a_replaced_file_is_read_from_the_start(self):
        self.put(title("old"), call("a", 1), text())
        self.check()
        os.rename(self.path, self.path + ".old")
        self.put(title("old"), call("b", 1, "light"), text(), text(), text())
        rows = self.check()
        self.assertEqual([row["agent_type"] for row in rows], ["light"])

    def test_a_replaced_file_with_the_same_end_is_told_by_its_inode(self):
        self.put(title("name-1"), call("a", 1), text(20000))
        self.check()
        os.rename(self.path, self.path + ".old")
        self.put(title("name-2"), call("a", 1, "wide"), text(20000), text())
        rows = self.check()
        self.assertEqual(rows[0]["agent_type"], "wide")

    def test_a_shrunk_file_is_read_from_the_start(self):
        self.put(title("old"), call("a", 1), text(), call("b", 2), title("new"))
        self.check()
        self.put(title("old"), call("a", 1))             # truncated in place
        rows = self.check()
        self.assertEqual(len(rows), 1)

    def test_a_shrunk_file_that_grew_past_the_old_offset_is_read_from_the_start(self):
        self.put(title("old"), call("a", 1), text())
        self.check()
        self.put(call("b", 2, "light"), *[text() for _ in range(5)])
        rows = self.check()
        self.assertEqual([row["agent_type"] for row in rows], ["light"])

    def test_a_same_size_overwrite_is_read_from_the_start(self):
        self.put(title("name-1"), call("a", 1), text(20000))    # changed far before the offset
        self.check()
        before = os.stat(self.path)
        time.sleep(0.02)    # past the clock tick of the last change: within it the file keeps its times
        self.overwrite(b'"deep"', b'"wide"')
        self.overwrite(b'"name-1"', b'"name-2"')
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        rows = self.check()
        self.assertEqual(rows[0]["agent_type"], "wide")

    def test_other_bytes_just_before_the_offset_are_read_from_the_start(self):
        self.put(text(), title("name-1"), call("a", 1))
        self.check()
        self.overwrite(b'"deep"', b'"wide"')
        self.overwrite(b'"name-1"', b'"name-2"')
        self.add(text())                                 # grew, so only those bytes tell
        rows = self.check()
        self.assertEqual(rows[0]["agent_type"], "wide")

    def test_an_unfinished_last_line_waits_for_its_end(self):
        line, name_line = call("b", 2, "이어짐"), title("끝난 제목")
        self.put(title("first"), call("a", 1))
        for data in (line, name_line):
            half = len(data) // 2
            self.add(data[:half])
            rows = self.check()
            count = len(rows)
            self.add(data[half:-1])                      # whole JSON, still no newline
            self.assertEqual(len(self.check()), count)
            self.add(data[-1:])
            rows = self.check()
        self.assertEqual([row["agent_type"] for row in rows], ["이어짐", "deep"])

    def test_a_file_that_starts_with_an_unfinished_line(self):
        line = call("a", 1)
        self.put(line[:20])
        self.assertEqual(self.check(), [])
        self.add(line[20:])
        self.assertEqual(len(self.check()), 1)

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
        self.assertEqual([row["active"] for row in self.check()], [False, False])


class BoundedScanTest(TailFixture):
    def test_a_bounded_scan_and_the_full_read_do_not_answer_for_each_other(self):
        self.put(call("old", 1), *[text() for _ in range(10)], call("new", 2, "light"))
        for _ in range(2):                               # either one first, unchanged or grown
            self.assertEqual(len(claude._tail_subagents(self.path)), 2)
            bounded = claude._tail_subagents(self.path, max_scan=9000)
            self.assertEqual([sub.agent_type for sub in bounded], ["light"])
            self.assertEqual(len(claude._tail_subagents(self.path)), 2)
            self.add(text(100))
        self.assertEqual(len(self.check()), 2)

    def test_rows_without_a_time_keep_the_bounded_order(self):
        """An attempt stream has no timestamps: the newest window's calls stay first."""
        untimed = [raw({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tid, "name": "Agent", "input": {"subagent_type": tid}}]}})
            for tid in ("a", "b", "c")]
        self.put(untimed[0], untimed[1], text(9000), untimed[2])
        bounded = claude._tail_subagents(self.path, max_scan=8 << 20)
        self.assertEqual([sub.agent_type for sub in bounded], ["c", "a", "b"])


class NextProcessTest(TailFixture):
    def kept(self):
        return [os.path.join(self.kept_folder, name) for name in os.listdir(self.kept_folder)]

    def reads(self):
        with mock.patch.object(claude, "_SUBAGENT_CACHE", {}):
            return self.read_bytes(claude._tail_subagents)

    def test_it_reads_the_end_it_checks_and_what_was_appended(self):
        self.put(call("a", 1), *[text() for _ in range(700)])
        size = os.path.getsize(self.path)
        self.assertGreaterEqual(self.reads(), size)
        self.assertLessEqual(self.reads(), claude._TAIL_BOUNDARY_BYTES)
        line = result("a", 2)
        self.add(line)
        self.assertLessEqual(self.reads(), 2 * (len(line) + claude._TAIL_BOUNDARY_BYTES))
        self.assertFalse(self.check()[0]["active"])

    def test_a_damaged_position_only_means_a_full_read(self):
        self.put(call("a", 1), result("a", 2), text(9000))
        self.check()
        (path,) = self.kept()
        with open(path, encoding="utf-8") as handle:
            whole = json.load(handle)
        for field, value in (("offset", -1), ("offset", 10 ** 9), ("identity", [1, 2]), ("calls", {"a": ["deep"]}),
                             ("ended", {"a": "soon"}), ("async_ids", {"a": 7}), ("boundary_sha256", "0" * 64)):
            damaged = json.loads(json.dumps(whole))
            damaged["value"][field] = value
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(damaged, handle)
            with self.subTest(field=field, value=value):
                self.assertEqual([row["active"] for row in self.check()], [False])

    def test_only_agents_are_kept_and_no_text_of_the_conversation(self):
        self.put(call("a", 1), ack("a", "ag-a", 2), result("shell", 3, "private words"), stopped("bg-shell", 4),
                 stopped("ag-a", 5), text())
        self.check()
        (path,) = self.kept()
        with open(path, encoding="utf-8") as handle:
            data = handle.read()
        value = json.loads(data)["value"]
        self.assertEqual((list(value["calls"]), value["ended"], value["async_ids"], list(value["notified"])),
                         (["a"], {}, {"a": "ag-a"}, ["ag-a"]))
        for words in ("private", "xxxx", "bg-shell"):
            self.assertNotIn(words, data)


class ShortReadTest(TailFixture):
    keep_bytes = claude._SUBAGENT_KEEP_BYTES

    def test_a_short_read_leaves_nothing(self):
        self.put(call("a", 1), text())
        self.check()
        self.assertFalse(os.path.exists(self.kept_folder))


class SweepTest(TailFixture):
    def test_a_month_unwritten_goes_and_the_rest_stays(self):
        os.makedirs(self.kept_folder)
        month = 31 * 86400
        for name, age in (("old.json", month), (".parse-left", month), ("recent.json", month - 2 * 86400)):
            path = os.path.join(self.kept_folder, name)
            with open(path, "w", encoding="utf-8"):
                pass
            os.utime(path, (time.time() - age,) * 2)
        with mock.patch.object(parse_cache, "_SWEPT", False):
            parse_cache.save(("ff-other", []), {})
            self.assertEqual(len(os.listdir(self.kept_folder)), 4)
            parse_cache.save(("00-sweeps", []), {})
            self.assertEqual(sorted(os.listdir(self.kept_folder)), ["00-sweeps.json", "ff-other.json", "recent.json"])
            with mock.patch.object(parse_cache, "_sweep") as again:
                parse_cache.save(("00-sweeps", []), {})
            again.assert_not_called()


class ReadAmountTest(TailFixture):
    def test_one_appended_line_reads_only_what_was_appended(self):
        self.put(call("a", 1), *[text() for _ in range(700)])
        size = os.path.getsize(self.path)
        self.assertGreater(size, 2_000_000)
        reader = claude._tail_subagents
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
        self.answers()
        self.assertLess(tracemalloc.get_traced_memory()[1], 2_000_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
