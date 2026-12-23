#!/usr/bin/env python3
"""What a worker's first text carries (memory-system D-97, ``reach.worker``).

Every command runs in ``tidy_isolation`` on synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import collections
import json
from pathlib import Path
import re
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from test_mem_reach import ELSEWHERE, ReachCase, day  # noqa: E402

LATEST = "# The user's latest shared rules, title and ID only"
ALSO = "# Also matching, title and ID only"
DIRECT = ["preference-origin:direct"]


class WorkerCase(ReachCase):
    def boot(self, *labels, turn="", query=None, args=()):
        """The text a worker with ``labels`` gets."""
        argv = [part for label in labels for part in ("--topic", label)]
        argv += [f"--turn={turn}"] if turn else []
        argv += ["--query", query] if query else []
        return self.ok("bootstrap-context", *argv, *args).stdout

    def parts(self, text):
        """``(bodies, matching titles, latest titles)`` as record ids."""
        out, at = ([], [], []), 1
        for line in text.splitlines():
            at = 2 if line.startswith(LATEST) else 1 if line.startswith(ALSO) else at
            if line.startswith("## ["):
                out[0].append(line.split()[2])
            elif line.startswith("- ["):
                out[at].append(line.split()[2])
        return out

    def shared(self, body, *topics, **kw):
        return self.put(body, scope="global", topics=list(topics), **kw)


class AmountTest(WorkerCase):
    def test_a_worker_without_a_label_gets_the_records_for_everyone_and_the_latest_preferences(self):
        everyone = [self.shared(f"for every reader {n}", "audience:all", back=n) for n in range(2)]
        latest = [self.shared(f"way of working said {n} days ago", back=n) for n in (3, 1, 7, 5, 9)]
        self.shared("a correction that held where it was said", rtype="user-correction")
        self.put("a preference of this project only")
        text = self.boot()
        self.assertEqual(self.parts(text), (everyone, [], [latest[1], latest[0], latest[3], latest[2]]))
        self.assertIn("· matched: audience:all\n  for every reader 0\n", text)
        self.assertRegex(text, r"way of working said 1 days ago · matched: latest\n")
        self.assertIn("not overriding the assignment", text.splitlines()[0])
        self.assertEqual(self.boot("unit:general/explore", "field:lab"), text)

    def test_three_for_everyone_then_this_work_fill_four_bodies_and_the_rest_are_titles(self):
        everyone = [self.shared(f"for every reader {n}", "audience:all", back=n) for n in range(4)]
        field = self.shared("rule of the field", "field:code", tags=DIRECT)
        unit = self.shared("rule of the unit", "unit:qa/code-review", tags=DIRECT)
        both = self.shared("for every reader of this field", "audience:all", "field:code", back=9)
        bodies, titles, latest = self.parts(self.boot("unit:qa/code-review", "field:code"))
        self.assertEqual(bodies, [*everyone[:3], unit])
        self.assertEqual(titles, [everyone[3], both, field])
        self.assertEqual(latest, [])

    def test_a_correction_labelled_for_this_work_still_arrives_and_a_lesson_never_does(self):
        kept = self.shared("a labelled correction", "field:code", rtype="user-correction")
        for topics in (["field:code"], ["audience:all"]):
            self.shared("a lesson an agent wrote " + topics[0], *topics, rtype="lesson")
        self.assertEqual(self.parts(self.boot("field:code")), ([kept], [], []))

    def test_the_text_stays_inside_its_bytes_and_still_ends_with_the_latest(self):
        for n in range(4):
            self.shared(f"{n} " + "아주 긴 규칙 " * 200, "audience:all" if n < 3 else "field:code", tags=DIRECT)
        for n in range(12):
            self.shared(f"제목으로만 갈 규칙 {n} " + "말 " * 60, "field:code")
        for n in range(6):
            self.shared(f"최근에 하신 말씀 {n} " + "말 " * 60, back=n)
        text = self.boot("field:code", turn="rt-1")
        self.assertLessEqual(len(text.encode("utf-8")), 6144)
        bodies, titles, latest = self.parts(text)
        self.assertGreaterEqual(len(bodies), 2)
        self.assertGreaterEqual(len(titles), 1)
        self.assertEqual(len(latest), 4)
        self.assertRegex(text, r"\(\+\d+ more matching records not listed\)")

    def test_a_cut_title_says_so(self):
        self.shared("로드맵에는 블록 문법을 그대로 가져다 쓰지 않고 시간축을 쓰되 구조도에는 늘 블록 문법을 쓰는 것으로 한다")
        self.shared("짧은 규칙은 그대로 보인다", back=1)
        cut, whole = [line for line in self.boot().splitlines() if line.startswith("- [")]
        self.assertRegex(cut, r"… · matched: latest$")
        self.assertIn(" 짧은 규칙은 그대로 보인다 · matched: latest", whole)

    def test_a_long_title_of_one_byte_letters_says_so_too(self):
        rid = self.shared("Report what ran and what it cannot show.")
        words = "When a review finds nothing, list the commands you ran and their limits, and do not claim a pass "
        for length, whole in ((120, True), (121, False), (128, False), (170, False)):
            title = (words + "for any of them " * 9)[:length - 1] + "."
            self.sql("UPDATE records SET headline=? WHERE id=?", (title, rid))
            line = next(line for line in self.boot().splitlines() if line.startswith("- ["))
            shown = line.split(f"{rid} ", 1)[1].split(" · matched: ")[0]
            self.assertEqual(shown == title, whole, (length, shown))
            self.assertEqual(shown.endswith("…"), not whole, (length, shown))

    def test_no_store_and_no_matching_record_print_nothing(self):
        self.put("a preference of this project only")
        self.assertEqual(self.boot().strip(), "")


class FenceTest(WorkerCase):
    def test_a_record_for_the_persons_own_window_never_reaches_a_worker(self):
        for topics in (["audience:main"], ["audience:main", "field:code"], ["audience:main", "unit:qa/test"]):
            self.shared("orchid words for the main window " + topics[-1], *topics)
        for labels in ((), ("field:code",), ("unit:qa/test", "field:code")):
            for query in (None, "orchid"):
                self.assertEqual(self.boot(*labels, query=query).strip(), "", (labels, query))
        self.assertIn("orchid words", self.text())              # the person's own session start shows them

    def test_a_condition_the_worker_does_not_answer_keeps_the_record_out(self):
        self.shared("for every reader of one unit", "audience:all", "unit:qa/test")
        self.shared("for every reader of one repository", "audience:all", "repo:" + ELSEWHERE)
        self.shared("for every reader of one field", "audience:all", "field:docs")
        self.shared("a preference for one unit", "unit:qa/test")
        self.shared("a preference for one field", "field:docs")
        self.shared("a preference for one repository", "repo:" + ELSEWHERE)
        self.put("another project's own words", topics=["audience:all"], project=ELSEWHERE)
        self.put("another project's field rule", topics=["field:code"], project=ELSEWHERE)
        self.assertEqual(self.boot().strip(), "")
        self.assertEqual(self.boot("unit:qa/code-review", "field:code").strip(), "")
        text = self.boot("unit:qa/test", "field:docs")
        self.assertEqual(text.count("matched: "), 4, text)
        self.assertNotIn("repository", text)

    def test_the_shared_fence_holds_in_every_part(self):
        def three(what, **kw):
            for topics in (["audience:all"], ["field:code"], []):
                self.shared(f"orchid {what} {topics}", *topics, **kw)
        three("put aside", tags=["reach:search-only:promoted"])
        three("flagged", injection_flag=1)
        three("expired", expires=day(1))
        three("replaced", status="superseded")
        rows = [self.shared(f"orchid in conflict {topics}", *topics)
                for topics in (["audience:all"], ["field:code"], [])]
        for rid in rows:
            self.sql("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id) VALUES('global',?,?,'d')",
                     (rid, "op-" + rid))
        self.assertEqual(self.boot("field:code", query="orchid").strip(), "")


class ShareTest(WorkerCase):
    def setUp(self):
        super().setUp()
        for n in range(3):
            self.shared(f"for every reader {n}", "audience:all")
        self.strong = [self.shared(f"direct rule {n:02d}", "field:lab", tags=DIRECT, strength=90 - n)
                       for n in range(12)]
        self.older = [self.shared(f"older rule {n:02d}", "field:lab") for n in range(18)]
        self.unit = self.shared("rule of the unit", "unit:analysis/analyze", "field:lab")

    def test_more_records_than_fit_are_shared_out_between_pieces_of_work(self):
        sent, bodies = collections.Counter(), set()
        for n in range(30):
            got = self.parts(self.boot("field:lab", turn=f"rt-{n}"))
            self.assertEqual((len(got[0]), len(got[1])), (4, 8))
            bodies.add(got[0][3])
            sent.update({*got[0], *got[1]})
        self.assertGreaterEqual(len(sent), 30)                     # of the 34 that hold for this field
        self.assertLess(sum(count for _rid, count in sent.most_common(10)) / sum(sent.values()), 0.7)
        self.assertLessEqual(bodies, set(self.strong))             # what the user said comes in full first
        self.assertGreater(len(bodies), 5)

    def test_workers_of_one_piece_of_work_get_the_same_share(self):
        first = self.boot("field:lab", turn="rt-1")
        self.assertEqual(self.boot("field:lab", turn="rt-1"), first)
        self.assertNotEqual(self.boot("field:lab", turn="rt-2"), first)
        self.assertEqual(self.boot("field:lab"), self.boot("field:lab"))
        self.assertEqual(self.parts(self.boot("field:lab"))[0][3], self.strong[0])   # no turn: the strongest

    def test_the_units_own_record_is_never_left_out_by_the_share(self):
        for n in range(12):
            got = self.parts(self.boot("unit:analysis/analyze", "field:lab", turn=f"rt-{n}"))
            self.assertIn(self.unit, got[1][:1])

    def test_nothing_is_written(self):
        before = self.sql("SELECT id,last_accessed,strength,updated FROM records ORDER BY id")
        self.boot("field:lab", turn="rt-1")
        self.assertEqual(self.sql("SELECT id,last_accessed,strength,updated FROM records ORDER BY id"), before)


if __name__ == "__main__":
    unittest.main()
