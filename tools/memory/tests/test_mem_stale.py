#!/usr/bin/env python3
"""What keeps memory from pointing at nothing and from showing finished work (memory-system D-17, D-97).

Every command runs in ``tidy_isolation`` on synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import subprocess
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools" / "memory"))

from test_mem_reach import WORK, ReachCase, day  # noqa: E402
import mem  # noqa: E402

PROMISE = "unresolved-obligation"


class ExpiryTest(ReachCase):
    """Records are put as rows, ``back`` days ago; a negative ``ends`` is a day still to come."""

    def row(self, rid):
        found = self.sql("SELECT tier,status,expires,superseded_by,updated FROM records WHERE id=?", (rid,))
        return tuple(found[0]) if found else None

    def replaced(self, body, by, **kw):
        return self.put(body, status="superseded", superseded_by=by, canonical_id=by, **kw)

    def working(self, body, ends, **kw):
        kw.setdefault("rtype", "note")
        return self.put(body, tier="working", expires=day(ends), back=20, **kw)

    def ends_live(self, rid):
        """Whether the chain from ``rid`` reaches a record that is there."""
        while True:
            row = self.row(rid)
            if row is None:
                return False
            if row[1] == "active":
                return True
            rid = row[3]

    def test_a_replacement_an_older_record_points_at_becomes_durable(self):
        new = self.working("the corrected plan", 1)
        old = self.replaced("the first plan", new)
        plain = self.working("an ordinary note of the same day", 1)
        report = self.ok("lifecycle").stdout
        self.assertIn(f"[keep] {new}", report)
        self.assertEqual(self.row(new)[0], "working")                # a report changes nothing
        updated = self.row(new)[4]
        self.ok("lifecycle", "--apply")
        self.assertEqual(self.row(new)[:3], ("durable", "active", None))
        self.assertEqual(self.row(new)[4], updated)                  # the same state on any device and day
        self.assertTrue(self.ends_live(old))
        self.assertIsNone(self.row(plain))
        self.assertIn("graduate", self.ok("log", "--limit", "5").stdout)

    def test_every_link_between_a_lasting_record_and_the_live_one_is_kept(self):
        last = self.working("third wording", 1)
        middle = self.replaced("second wording", last, tier="working", expires=day(2), back=22)
        first = self.replaced("first wording", middle)
        self.ok("lifecycle", "--apply")
        self.assertTrue(self.ends_live(first))
        self.assertEqual((self.row(middle)[:2], self.row(last)[:2]),
                         (("durable", "superseded"), ("durable", "active")))

    def test_a_chain_of_working_records_expires_as_before(self):
        last = self.working("newest of a passing matter", 1)
        middle = self.replaced("middle of a passing matter", last, tier="working", expires=day(1), back=22)
        first = self.replaced("oldest of a passing matter", middle, tier="working", expires=day(3), back=24)
        self.ok("lifecycle", "--apply")
        self.assertEqual([self.row(rid) for rid in (first, middle, last)], [None] * 3)

    def test_only_the_last_three_days_count_and_nothing_else_is_touched_early(self):
        rows = {}
        for ends in (0, -2, -3):                                     # today, two days ahead, three days ahead
            rows[ends] = self.working(f"replacement ending {ends}", ends)
            self.replaced(f"lasting record {ends}", rows[ends])
        plain = self.working("an ordinary note of today", 0)
        self.ok("lifecycle", "--apply")
        self.assertEqual({ends: self.row(rid)[0] for ends, rid in rows.items()},
                         {0: "durable", -2: "durable", -3: "working"})
        self.assertEqual(self.row(plain)[0], "working")

    def test_received_and_finished_promises_do_not_pile_up_in_open_work(self):
        received = self.working("PILE received promise", 1, rtype=PROMISE, delivery_state="consumed")
        self.replaced("lasting record the received promise replaced", received, rtype="fact")
        ending = self.working("the note that closed it", 1)
        finished = self.replaced("PILE finished promise", ending, rtype=PROMISE, tier="working", expires=day(1))
        self.replaced("lasting record the finished promise replaced", finished, rtype="fact")
        loose = self.working("PILE promise nobody replaced anything with", 1, rtype=PROMISE)
        waiting = self.working("a delivery still waiting", 30, rtype="handoff", delivery_state="pending")
        self.ok("lifecycle", "--apply")
        self.assertEqual([self.row(rid)[0] for rid in (received, finished, waiting)],
                         ["durable", "durable", "working"])
        self.assertIsNone(self.row(loose))                           # an ordinary one expires as before
        self.assertEqual([line for line in self.sections().get(WORK, []) if "PILE" in line], [])


class ClosingTest(ReachCase):
    ENDED = "[이행 2026-12-22 13:11, 감독] 약속 「다음 주에 표를 다시 그린다」 이행: 표를 다시 그려 넣었다."

    def tags(self, rid):
        return json.loads(self.sql("SELECT tags FROM records WHERE id=?", (rid,))[0][0])

    def close(self, body, *, rtype="note", old_type=PROMISE, tier="working"):
        old = self.put("a promise about: " + body, rtype=old_type)
        new = self.put(body, rtype=rtype, tier=tier)
        self.ok("supersede", old, "--by", new)
        return old, new

    def test_a_record_that_closes_a_promise_is_found_and_not_shown(self):
        _old, new = self.close(self.ENDED)
        self.assertEqual(self.tags(new), ["reach:search-only:done"])
        self.assertNotIn("표를 다시 그려", self.text())
        self.ok("index", "--rebuild")
        self.assertIn(new, self.ok("recall", "다시 그려", "--no-touch").stdout)
        self.assertIn("표를 다시 그려", self.old("inject").stdout)   # a release that does not know the tag

    def test_taking_the_closing_back_leaves_the_promise_shown(self):
        old, new = self.close(self.ENDED)
        self.ok("delete", new)
        self.ok("activate", old)
        self.assertEqual(self.tags(old), [])
        self.assertIn("a promise about", self.text())

    def test_no_open_work_rule_or_choice_is_ever_put_aside(self):
        for body in ("[이행 2026-12-22] 표를 다시 그렸다. 남은 것: 그림 설명은 따로 진행 중.",
                     "해결: 표를 고쳤다. 실제 화면 확인은 아직이다.",
                     "완료(12-22): 표를 고침, 배포 대기",
                     "해결(12-15): 녹음을 고침. 재생 확인은 [94]에 넘김",
                     "done: table redrawn, caption still pending",
                     "[이행] 표를 고쳤다. 남은 것 없음. 다만 설치는 보류.",
                     "[해결·갱신 2026-12-07] 표를 고쳤다.",
                     "완료 알림은 한 번만 보낸다.",
                     "표를 다시 그렸다. 이행됨."):
            with self.subTest(body=body):
                self.assertEqual(self.tags(self.close(body)[1]), [])
        for rtype in ("decision", "user-correction", "convention", "lesson", "feedback", PROMISE, "obligation"):
            with self.subTest(rtype=rtype):
                self.assertEqual(self.tags(self.close(f"해결: {rtype} 표를 고쳤다", rtype=rtype)[1]), [])
        # What it replaces has to be a promise: a corrected fact stays shown.
        self.assertEqual(self.tags(self.close("해결: 사실 기록을 고쳤다", old_type="fact")[1]), [])

    def test_the_words_of_an_ending(self):
        for body, ended in (("이행됨(2026-12-16 15:50): 「나중에 한다」던 정리를 했다", True),
                            ("[해결 확인] 알림 중복", True), ("해결 확인: 닫힌 화면의 오응답", True),
                            ("[이행 2026-12-22] 고쳤다. 남은 것 없음 — 원하면 말씀하시기로 함(하지 않음).", True),
                            ("Resolved: the table is redrawn", True), ("[done] table redrawn", True),
                            ("완료 여부를 물으면 바로 확인한다", False), ("done right, a table needs a caption", False),
                            ("해결: 표는 고쳤고 다음 걸음은 그림이다", False)):
            with self.subTest(body=body):
                self.assertEqual(mem.says_it_ended("note", body, body), ended)

    def test_a_tidy_batch_marks_and_undoes_its_own_endings(self):
        old = self.put("a promise the batch closes", rtype=PROMISE)
        new = self.put("해결: 묶음이 닫은 약속", rtype="note", tier="working")
        self.iso.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT / 'tools/memory')!r}); import mem\n"
                      f"assert mem.supersede({old!r}, {new!r})"], cwd=self.proj)
        self.assertEqual(self.sql("SELECT status FROM records WHERE id=?", (old,))[0][0], "superseded")
        self.assertEqual(self.tags(new), [])


class SignalTest(ReachCase):
    def test_every_signal_line_names_records_to_act_on(self):
        for n in range(82):
            self.put(f"distinct lasting note number {n}", rtype="fact")
        self.open_items(3, expires=day(-1))
        self.put("a flagged note", rtype="fact", injection_flag=1)
        opening = "the same long opening of a template that runs well past the eighty characters compared here "
        for step in (3, 7):                                          # one opening, two different bodies
            self.put(opening + " ".join(str(n ** step) for n in range(20, 60)), rtype="lesson")
        text = self.text(extra={"MEM_INJECT_CLEANUP_LINES": "9"})
        self.assertNotIn("Cleanup signals", text)
        self.assertNotRegex(text, r"ceiling|near expiry|injection-flagged|near-dup")
        twins = [self.put(opening + "and the same rest of the note " * 3 + end, rtype="lesson") for end in ("one", "two")]
        text = self.text(extra={"MEM_INJECT_CLEANUP_LINES": "9"})
        signals = text.split("Cleanup signals", 1)[1].split("\n\n", 1)[0].splitlines()[1:]
        self.assertEqual(len(signals), 1, signals)
        self.assertTrue(all(rid in signals[0] for rid in twins), signals)
        self.assertNotIn("durable-ceiling", self.mem("doctor").stdout)


class ListTest(ReachCase):
    """``measure/stale_list.py``: what counts as gone, and what is never listed."""

    def listed(self, *args):
        out = self.iso.root / f"list-{len(list(self.iso.root.glob('list-*')))}.json"
        run = subprocess.run([sys.executable, str(ROOT / "tools/memory/measure/stale_list.py"), "list", "--db",
                              str(self.db_path()), "--out", str(out), "--seconds", "30", *args],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        made = json.loads(out.read_text())
        items = {item["id"]: item for item in made["items"]}
        self.assertFalse([rid for rid in (*items, *made["left_as_they_are"]) if rid in run.stdout])
        return items, json.loads(run.stdout), made["left_as_they_are"]

    def db_path(self):
        return next(row[2] for row in self.sql("PRAGMA database_list") if row[1] == "main")

    def test_only_places_this_device_can_tell_are_gone(self):
        folder = Path(self.proj)
        (folder / "tools").mkdir(exist_ok=True)
        (folder / "tools/kept.py").write_text("")
        campaigns = folder / ".agent_reports/campaigns"
        (campaigns / "2026-12-01_garden/2026-12-05_seed-list/artifacts").mkdir(parents=True)
        (campaigns / "2026-12-01_garden/2026-12-05_seed-list/artifacts/report.md").write_text("")
        locked = folder / ".agent_reports/research"
        locked.mkdir()
        put = lambda body, rtype="artifact-pointer", **kw: self.put(body, rtype=rtype, **kw)
        gone = put("정본은 .agent_reports/plans/2026-11-01_old-plan/plan.md에 있다")
        moved = put("보고서 .claude_reports/campaigns/2026-11-30_yard/2026-12-05_seed-list/report.md")
        clear = {
            "a code path git cannot tell about": put("규칙은 tools/removed.py에 있다", "fact"),
            "there": put("보고서 .agent_reports/campaigns/2026-12-01_garden/2026-12-05_seed-list/artifacts/report.md"),
            "one of two": put("보고서 .agent_reports/campaigns/2026-12-01_garden/2026-12-05_seed-list/artifacts/report.md와 "
                              ".agent_reports/plans/2026-11-01_b/plan.md", "fact"),
            "another machine": put("원본은 moving4:/home/nas/none/set-a.md에 있다"),
            "a home of some device": put("설정은 ~/.config/none-such/tool.json에 있다"),
            "a pattern": put("결과는 .agent_reports/plans/none-*/plan.md 꼴이다"),
            "no folder of that name": put("모델은 vendor/model-3.bin이다", "fact"),
            "closed folder": put("조사 .agent_reports/research/2026-11-02_deep/report.md"),
            "another project": put("정본은 .agent_reports/plans/2026-11-01_x/plan.md", project="git:example.com/other/one"),
            "a rule": put("사용자 결정: 표는 가로로 둔다. 정본 .agent_reports/plans/2026-11-01_old/plan.md", "project"),
            "a convention": put("이름은 .agent_reports/plans/2026-11-01_names/plan.md를 따른다", "convention"),
            "a correction": put("표는 .agent_reports/plans/2026-11-01_t/plan.md처럼", "user-correction"),
            "open work": put("해결: 하나를 고침", PROMISE),
            "left over": put("해결: 고쳤다. 남은 것: 확인", "note"),
            "put aside before": put("해결 확인: 예전 일", "note", tags=["reach:search-only:done"]),
        }
        done = put("해결 확인: 화면 오응답")
        locked.chmod(0)
        try:
            items, counts, left = self.listed("--label-root", str(folder.parent))
        finally:
            locked.chmod(0o755)
        self.assertEqual({name for name, rid in clear.items() if rid in items}, set())
        self.assertEqual({rid: (item["action"], item["reason"]) for rid, item in items.items()}, {
            gone: ("search_only", "gone"), done: ("search_only", "done"), moved: ("replace", "gone")})
        self.assertEqual(list(items[moved]["new_place"].values()),
                         [str(campaigns / "2026-12-01_garden/2026-12-05_seed-list/artifacts/report.md")])
        self.assertEqual(counts["list"]["replace"], 1)
        self.assertEqual({why: left.get(clear[name]) for name, why in (
            ("a rule", "every_place_gone_but_holds_a_rule"), ("one of two", "some_places_gone"),
            ("closed folder", "not_checkable"), ("a home of some device", "not_checkable"))},
            {why: why for why in ("every_place_gone_but_holds_a_rule", "some_places_gone", "not_checkable")})
        self.assertEqual(counts["places"]["every_place_gone_but_holds_a_rule"], 1)

    def test_a_code_path_is_read_from_the_index_of_its_repository(self):
        sys.path.insert(0, str(ROOT / "tools/memory/measure"))
        import stale_list
        repository = self.iso.root / "repository"
        (repository / "app/lib").mkdir(parents=True)
        (repository / "app/lib/order.ts").write_text("")
        for args in (("init", "-q"), ("add", "."),):
            subprocess.run(["git", "-C", str(repository), *args], check=True, capture_output=True)
        repos = stale_list.Repositories({})
        self.assertEqual([repos.holds(repository, path) for path in ("lib/order.ts", "app/lib/order.ts", "lib/gone.ts")],
                         [True, True, False])                        # written from inside its package or not
        self.assertIsNone(repos.holds(self.iso.root, "lib/order.ts"))

    def test_score_with_a_store_leaves_out_what_was_put_aside(self):
        ids = {name: self.put(f"judged {name}", rtype="fact", tags=tags) for name, tags in
               (("wrong", ()), ("aside", ("reach:search-only:gone",)), ("right", ()))}
        judged = self.iso.root / "judged.json"
        judged.write_text(json.dumps({"stale_pop": {"N": 3}, "stale": [
            {"id": ids["wrong"], "verdict": "stale"}, {"id": ids["aside"], "verdict": "stale"},
            {"id": ids["right"], "verdict": "ok"}]}))
        run = subprocess.run([sys.executable, str(ROOT / "tools/memory/measure/stale_measure.py"), "score",
                              str(judged), "--db", str(self.db_path())], capture_output=True, text=True, timeout=60)
        report = json.loads(run.stdout)
        self.assertEqual((report["stale_share"][:2], report["now"]["stale_still_shown"][:2]), ([2, 3], [1, 3]))
        self.assertEqual(report["now"]["replaced_or_put_aside"], {"stale": 1})


if __name__ == "__main__":
    unittest.main()
