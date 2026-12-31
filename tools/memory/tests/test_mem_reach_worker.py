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
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from test_mem_heads import HeadsCase, PLACED, PLAIN  # noqa: E402
from test_mem_reach import ELSEWHERE, ReachCase, day  # noqa: E402
from test_mem_structure import MEM  # noqa: E402

LATEST = "# The user's latest shared rules, title and ID only"
ALSO = "# Also matching, title and ID only"
DIRECT = ["preference-origin:direct"]
WINDOW = PLACED.replace("## Around the desk", "## Around the desk (audience:main)")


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

    def test_three_for_everyone_then_this_work_fill_the_bodies_and_the_rest_are_titles(self):
        everyone = [self.shared(f"for every reader {n}", "audience:all", back=n) for n in range(4)]
        field = self.shared("rule of the field", "field:code", tags=DIRECT)
        unit = self.shared("rule of the unit", "unit:qa/code-review", tags=DIRECT)
        both = self.shared("for every reader of this field", "audience:all", "field:code", back=9)
        bodies, titles, latest = self.parts(self.boot("unit:qa/code-review", "field:code"))
        self.assertEqual(bodies, [*everyone[:3], unit, field])   # a fourth for everyone is not this work's
        self.assertEqual(titles, [everyone[3], both])
        self.assertEqual(latest, [])

    def test_this_works_records_fill_six_bodies_then_five_titles_and_a_count(self):
        everyone = [self.shared(f"for every reader {n}", "audience:all", back=n) for n in range(3)]
        work = [self.shared(f"rule of the field {n:02d}", "field:code", tags=DIRECT, strength=90 - n)
                for n in range(12)]
        text = self.boot("field:code")
        bodies, titles, latest = self.parts(text)
        self.assertEqual(bodies, [*everyone, *work[:3]])
        self.assertEqual(titles, work[3:8])
        self.assertEqual(latest, [])
        self.assertIn("\n(+4 more matching records not listed)", text)

    def test_a_body_of_this_work_past_the_bytes_is_still_a_title(self):
        everyone = [self.shared(f"{n} " + "아주 긴 규칙 " * 200, "audience:all", back=n) for n in range(3)]
        work = [self.shared(f"{n} " + "이 일의 긴 규칙 " * 200, "field:code", tags=DIRECT, strength=90 - n)
                for n in range(3)]
        text = self.boot("field:code")
        self.assertLessEqual(len(text.encode("utf-8")), 6144)
        self.assertEqual(self.parts(text), (everyone, work, []))

    def test_bodies_past_four_and_fewer_titles_come_only_with_records_of_this_work(self):
        everyone = [self.shared(f"for every reader {n}", "audience:all", back=n) for n in range(6)]
        got = self.parts(self.boot())                    # no label: what is for everyone, as before
        self.assertEqual(got, (everyone[:4], everyone[4:], []))
        hits = [self.shared(f"orchid note {n:02d}", rtype="decision", back=n) for n in range(12)]
        self.sql("INSERT INTO records_capsule_fts(id,headline,canonical_id) "
                 "SELECT id,headline,id FROM records WHERE type='decision'")
        text = self.boot(query="orchid")                 # looked-up words still stop at four bodies
        self.assertEqual(tuple(map(len, self.parts(text))), (4, 8, 0))
        self.assertEqual(self.boot("field:lab", query="orchid"), text)
        work = self.shared("rule of the field", "field:code", tags=DIRECT)
        bodies, titles, _latest = self.parts(self.boot("field:code", query="orchid"))
        self.assertEqual((bodies, len(titles)), ([*everyone[:3], work], 8))    # one of this work: still four
        more = self.shared("another rule of the field", "field:code", tags=DIRECT)
        bodies, titles, _latest = self.parts(self.boot("field:code", query="orchid"))
        self.assertEqual((set(bodies[3:]), len(bodies), len(titles)), ({work, more}, 5, 5))
        self.assertTrue(set(hits) & set(titles))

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
            self.assertEqual((len(got[0]), len(got[1])), (6, 5))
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

    def test_rules_near_what_the_task_is_for_come_first(self):
        said = {name: self.shared(body, "field:lab") for name, body in (
            ("slides", "발표 슬라이드 문구는 짧은 명사구로 쓴다"), ("plot", "스펙트로그램 색은 어두운 바탕에 맞춘다"),
            ("words", "문장 끝을 줄표로 잇지 않는다"))}
        far = self.shared("색인표 이름은 영어로 쓴다", "unit:analysis/analyze", "field:lab")
        labels = ("--topic", "field:lab", "--turn=rt-1", "--examples-stdin")

        def got(task, *more):
            done = self.iso.run([sys.executable, str(MEM), "bootstrap-context", *more, *labels], input=task, cwd=self.proj)
            self.assertEqual(done.returncode, 0, done.stderr)
            return self.parts(done.stdout.split("\0")[0])

        task = "Assignment: Intent: 발표 슬라이드의 문구를 다듬는다\nWhy: 문장이 길다\nScope: 스펙트로그램 색 이름"
        near = got(task)
        self.assertEqual(near[1][:2], [said["slides"], said["words"]])      # Scope is not what the work is for
        self.assertEqual(near, got(task))
        self.assertEqual((len(near[0]), len(near[1]), near[2]), (6, 5, []))  # the amount of any other task
        self.assertIn(near[0][3], self.strong)                               # what the user said still comes in full
        titles = got(task, "--topic", "unit:analysis/analyze")[1]             # the unit's own still come before
        self.assertEqual((set(titles[:2]), titles[2]), ({far, self.unit}, said["slides"]))
        # A task without those lines, and an unreadable one, are shared out as before.
        for other in ("Assignment:\nRun the requested portable harness work.\nscope=발표 슬라이드", ""):
            self.assertEqual(got(other), self.parts(self.boot("field:lab", turn="rt-1")))

    def test_the_units_own_record_is_never_left_out_by_the_share(self):
        for n in range(12):
            got = self.parts(self.boot("unit:analysis/analyze", "field:lab", turn=f"rt-{n}"))
            self.assertIn(self.unit, got[1][:1])

    def test_nothing_is_written(self):
        before = self.sql("SELECT id,last_accessed,strength,updated FROM records ORDER BY id")
        self.boot("field:lab", turn="rt-1")
        self.assertEqual(self.sql("SELECT id,last_accessed,strength,updated FROM records ORDER BY id"), before)


class LinkedPartTest(WorkerCase, HeadsCase):
    """A record that names no field reaches the workers of the field its part stands under (D-108)."""

    def slides(self, body, *topics, **kw):
        """A shared record filed under ``Slides``, which ``PLACED`` puts under docs and design."""
        rid = self.shared(body, *topics, **kw)
        self.file(rid, "Slides", "global")
        return rid

    def why(self, text, rid):
        return next(line for line in text.splitlines() if f" {rid} " in line).split(" · matched: ")[1]

    def test_the_records_of_a_linked_part_that_name_no_field_stand_with_the_labelled_ones(self):
        self.set_list(PLACED, "--scope", "global")
        plain = self.slides("a slide has one message", tags=DIRECT)
        labelled = self.slides("docs slides are drafted first", "field:docs", tags=DIRECT)
        other = self.slides("code slides are generated", "field:code", tags=DIRECT)
        elsewhere = self.shared("a letter starts with its request", rtype="user-correction", tags=DIRECT)
        self.file(elsewhere, "Letters, calls", "global")          # a part under no field
        self.file(plain, "Machines", "global")                    # and one of two parts is enough
        for field in ("docs", "design"):
            text = self.boot("field:" + field)
            bodies, titles, latest = self.parts(text)
            self.assertIn(plain, bodies, field)
            self.assertEqual(self.why(text, plain), f"part of field:{field} · direct")
            self.assertEqual(labelled in bodies, field == "docs")
            self.assertNotIn(other, bodies + titles)              # it names its field: it goes there alone
            self.assertNotIn(elsewhere, bodies + titles)
            self.assertNotIn(plain, latest)                        # shown once
        self.assertEqual(self.why(self.boot("field:docs"), labelled), "field:docs · direct")
        self.assertEqual(self.parts(self.boot("field:code"))[0], [other])

    def test_a_part_under_a_field_name_nobody_knows_does_not_reach_that_worker(self):
        self.set_list("project-parts\n## field: dosc\n- Slides: talks and posters\n", "--scope", "global")
        filed = self.slides("a slide has one message", tags=DIRECT)
        text = self.boot("field:dosc")      # the index counts dosc as no field either: no link reaches this worker
        self.assertEqual([*self.parts(text)[0], *self.parts(text)[1]], [])
        self.assertNotIn("part of field:dosc", text)
        self.assertIn("dosc", self.heads()["unread"])
        self.shared("a rule labelled dosc", "field:dosc", tags=DIRECT)
        text = self.boot("field:dosc")                              # labelled somewhere, the name is known
        self.assertIn(filed, self.parts(text)[0])
        self.assertEqual(self.why(text, filed), "part of field:dosc · direct")
        self.assertNotIn(filed, self.parts(text)[2])

    def test_a_list_of_this_project_links_its_parts_and_a_former_name_still_counts(self):
        self.set_list("project-parts\n## field: lab\n- Kiln: firing\n")
        rid = self.put("the kiln cools overnight", rtype="decision")
        self.file(rid, "Kiln")
        self.set_list("project-parts\n## field: lab\n- Furnace (was: Kiln): firing\n")
        self.assertEqual(self.why(self.boot("field:lab"), rid), "part of field:lab")
        self.assertEqual(self.boot("field:docs").strip(), "")

    def test_the_fences_hold_for_what_a_part_brings(self):
        self.set_list(PLACED, "--scope", "global")
        self.slides("orchid lesson", rtype="lesson")
        self.slides("orchid for the main window", "audience:main")
        self.slides("orchid of one repository", "repo:" + ELSEWHERE)
        for column, value in (("tags", json.dumps(["reach:search-only:promoted"])), ("injection_flag", 1),
                              ("expires", day(1)), ("status", "superseded")):     # changed after it was filed
            self.sql(f"UPDATE records SET {column}=? WHERE id=?", (value, self.slides("orchid " + column)))
        rewritten = self.slides("orchid before it was rewritten", rtype="user-correction")
        self.sql("UPDATE records SET body='orchid says something else now' WHERE id=?", (rewritten,))
        self.assertEqual(self.boot("field:docs").strip(), "")
        unit = self.slides("orchid for one unit", "unit:qa/test", rtype="user-correction")
        self.assertEqual(self.parts(self.boot("field:docs"))[0], [unit])      # an owner answers no unit
        self.assertEqual(self.boot("unit:editorial/write", "field:docs").strip(), "")

    def test_a_worker_no_part_is_linked_to_gets_the_same_bytes(self):
        self.fill(PLAIN)
        self.slides("a slide is read from the back row")
        self.shared("for every reader", "audience:all")
        self.shared("rule of a unit", "unit:qa/test", tags=DIRECT)
        cases = ((), ("unit:qa/test",), ("field:plan",), ("field:docs",), ("unit:editorial/write", "field:design"))
        before = {labels: self.boot(*labels, turn="rt-1") for labels in cases}
        self.set_list(PLACED, "--scope", "global")
        after = {labels: self.boot(*labels, turn="rt-1") for labels in cases}
        for labels in cases[:3]:
            self.assertEqual(after[labels], before[labels], labels)
        for labels in cases[3:]:
            added = [line for line in after[labels].splitlines() if "part of field:" in line]
            self.assertTrue(added, labels)
            old, new = self.parts(before[labels]), self.parts(after[labels])
            self.assertLessEqual({*old[0], *old[1], *old[2]}, {*new[0], *new[1], *new[2]})

    def test_a_part_that_cannot_be_read_costs_nothing_the_labels_give(self):
        self.fill(PLAIN)                                       # no list line links a part to a field
        self.slides("a slide is read from the back row")
        self.shared("for every reader", "audience:all")
        labels = ("field:docs",)
        unlinked = self.boot(*labels, turn="rt-1")
        self.set_list(PLACED, "--scope", "global")
        self.assertIn("part of field:docs", self.boot(*labels, turn="rt-1"))
        self.sql("ALTER TABLE structure_part RENAME COLUMN part_key TO gone")
        self.assertEqual(self.boot(*labels, turn="rt-1"), unlinked)
        self.assertIn("docs rule", unlinked)

    def test_another_failure_of_that_reading_still_leaves_the_text_empty(self):
        import heads, mem
        self.fill(PLACED)
        self.shared("rule of the field", "field:docs")
        with mock.patch.object(mem, "DB", self.iso.mem_store / "memory.db"):
            def read():
                return mem.bootstrap_context([], cwd=self.proj, topics=["field:docs"])
            self.assertIn("rule of the field", read())
            with mock.patch.object(heads, "linked", side_effect=ValueError("not of the store")):
                self.assertEqual(read(), "")


class WindowGroupTest(WorkerCase, HeadsCase):
    """A shared preference filed only in groups marked for a person's window is not among a worker's latest (D-110)."""

    def preferences(self):
        """Newest first: two filed only in the marked group, then four that stay a worker's."""
        for name, back, parts in (("window", 0, ("Letters, calls",)), ("window_twice", 1, ("Letters, calls", "Machines")),
                                  ("mixed", 2, ("Letters, calls", "Working habits")),
                                  ("linked", 3, ("Machines", "Slides")), ("loose", 4, ()), ("field_only", 5, ("Slides",))):
            rid = self.shared(f"a way of working, {name}", back=back)
            for part in parts:
                self.file(rid, part, "global")
            setattr(self, name, rid)

    def everyone_and_field(self):
        self.everyone = self.shared("for every reader", "audience:all")
        self.labelled = self.shared("a rule of the field", "field:code", tags=DIRECT)
        for rid in (self.everyone, self.labelled):
            self.file(rid, "Letters, calls", "global")

    def test_the_latest_rules_pass_over_what_is_filed_only_for_the_window(self):
        self.set_list(PLACED, "--scope", "global")
        self.preferences()
        self.everyone_and_field()
        cases = ((), ("unit:qa/test",), ("field:code",))
        before = {labels: self.parts(self.boot(*labels, turn="rt-1")) for labels in cases}
        window_start = self.text()
        self.set_list(WINDOW, "--scope", "global")
        for labels in cases:
            bodies, titles, latest = self.parts(self.boot(*labels, turn="rt-1"))
            self.assertEqual(before[labels][2], [self.window, self.window_twice, self.mixed, self.linked], labels)
            self.assertEqual(latest, [self.mixed, self.linked, self.loose, self.field_only], labels)
            self.assertEqual((bodies, titles), before[labels][:2], labels)    # for everyone and by label: as before
        self.assertIn(self.labelled, self.parts(self.boot("field:code"))[0])
        self.assertEqual(self.text(), window_start)                            # the person's own window: as before

    def test_without_a_mark_or_a_list_to_read_the_text_is_the_same_bytes(self):
        self.set_list(PLACED, "--scope", "global")
        self.preferences()
        unmarked = self.boot()
        self.assertEqual(self.parts(unmarked)[2], [self.window, self.window_twice, self.mixed, self.linked])
        self.set_list(WINDOW, "--scope", "global")
        self.assertNotEqual(self.boot(), unmarked)
        self.sql("UPDATE records SET injection_flag=1 WHERE source='project-parts' AND scope='global'")  # no list
        self.assertEqual(self.boot(), unmarked)
        self.sql("UPDATE records SET injection_flag=0 WHERE source='project-parts' AND scope='global'")
        self.sql("ALTER TABLE structure_part RENAME COLUMN part_key TO gone")           # parts that cannot be read
        self.assertEqual(self.boot(), unmarked)

    def test_a_record_the_filter_cannot_read_leaves_the_text_there(self):
        self.set_list(WINDOW, "--scope", "global")
        self.preferences()
        self.assertNotEqual(self.boot().strip(), "")
        self.sql("UPDATE records SET body=CAST(x'00ff10' AS BLOB) WHERE id=?", (self.window,))   # no text can hold it
        self.assertNotEqual(self.boot().strip(), "")       # the filter steps aside; the worker still gets its text

    def test_a_part_row_that_no_longer_holds_files_the_record_nowhere(self):
        self.set_list(WINDOW, "--scope", "global")
        rid = self.shared("before it was rewritten")
        self.file(rid, "Letters, calls", "global")
        self.assertEqual(self.boot().strip(), "")
        self.sql("UPDATE records SET body='says something else now' WHERE id=?", (rid,))
        self.assertEqual(self.parts(self.boot())[2], [rid])


if __name__ == "__main__":
    unittest.main()
