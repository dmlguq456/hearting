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
from unittest import mock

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

    def test_a_record_that_only_ends_a_day_later_makes_nothing_durable(self):
        older = self.working("older wording kept", 0)
        newer = self.replaced("newer duplicate that ends a day later", older, tier="working", expires=day(-1), back=19)
        self.ok("lifecycle", "--apply")
        self.assertEqual(self.row(older)[0], "working")
        self.sql("UPDATE records SET expires=? WHERE id IN (?,?)", (day(1), older, newer))
        self.ok("lifecycle", "--apply")
        self.assertEqual((self.row(older), self.row(newer)), (None, None))
        # A late run that finds both past their day deletes both, too.
        target = self.working("late target", 3)
        referrer = self.replaced("late referrer", target, tier="working", expires=day(2), back=22)
        self.ok("lifecycle", "--apply")
        self.assertEqual((self.row(target), self.row(referrer)), (None, None))

    def test_a_link_that_will_be_kept_later_already_keeps_its_replacement(self):
        last = self.working("newest wording, ending first", 0)
        middle = self.replaced("middle wording, ending in ten days", last, tier="working", expires=day(-10), back=11)
        first = self.replaced("lasting first wording", middle)
        self.ok("lifecycle", "--apply")
        self.assertEqual((self.row(last)[0], self.row(middle)[0]), ("durable", "working"))
        self.assertTrue(self.ends_live(first))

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
    ENDED = "[이행 2026-12-22 13:11, 감독] 약속 「다음 주에 표를 다시 그린다」 이행: 표를 다시 그려 넣었다. 남은 것 없음."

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

    # Work left, in words no list foresaw: the 25 sentences of the 2026-12-24 review, all of them taken for
    # an ending while the rule was "no word of something left".
    LEFT = (
        "[이행 2026-12-23] PR은 올렸다. 설치 두 대가 남았다.",
        "[이행 2026-12-23] 코드는 고쳤다. 남는 것: 네 서버 설치.",
        "[이행 2026-12-23] 코드는 고쳤다. 남는 일은 설치다.",
        "[이행 2026-12-23] 보고서를 냈다. 다만 설치는 [74] 몫이다.",
        "[이행 2026-12-23] 절반을 옮겼다. 나머지는 [5f]가 옮긴다.",
        "[이행 2026-12-23] 코드는 올렸고 설치는 [74]가 맡는다.",
        "[이행 2026-12-23] 코드는 올렸고 설치는 [74]에 넘긴다.",
        "[이행 2026-12-23] 코드는 올렸다. 설치 뒤 값을 다시 잰다.",
        "[이행 2026-12-23] 코드는 올렸다. 병합·설치 전.",
        "[이행 2026-12-23] 코드는 올렸다. 설치는 안 함.",
        "[이행 2026-12-23] 코드는 올렸다. 맥북은 켜지면 확인하겠다.",
        "[이행 1/3] 첫 단계를 끝냈다.",
        "이행: PR 생성까지. 병합은 사용자 확인 뒤.",
        "[이행 2026-12-23] 남은 일 없다고 볼 수 없다.",
        "[이행 2026-12-23] 남은 것은 없지 않다.",
        "[이행 2026-12-23] 검토 쪽은 남은 일 없음. 설치는 후속으로 해야 한다.",
        "[이행 2026-12-23] 검토 쪽은 남은 것 없음. 설치는 못 했다.",
        "done: review finished, nothing left there but the install is for later.",
        "[이행 2026-12-23] 표를 고쳤다. 사용자 답 「설치는 아직 하지 마」.",
        "done: code merged; install on two hosts outstanding.",
        "done: code merged; install not done.",
        "done: code merged; needs install on two hosts.",
        "done: code merged; follow up tomorrow.",
        "done: code merged; the install is blocked.",
        "Fulfilled: PR opened; merge is with the supervisor.")
    # "Nothing left", but not said of the whole record or not its last word.
    SAID_OF_A_PART = (
        "[이행 2026-12-23] 검토 쪽은 남은 것 없음. 설치 두 대가 남았다.",
        "[이행 2026-12-23] 표를 고쳤다. 검토 쪽은 남은 것 없음.",
        "[이행 2026-12-23] 표를 고쳤다. 남은 것 없음. 다만 설치는 감독 몫이다.",
        "[이행 2026-12-23] 표를 고쳤다. 남은 것 없음은 아니다.",
        "[이행 2026-12-23] 설치 대기. 남은 것 없음.",
        "[이행 2026-12-23] 표를 고쳤다. 사용자 답 「남은 것 없음」",
        "완료: 1차\n남은 것 없음\n설치 두 대가 남았다",
        "done: merged. Nothing left on my side; install outstanding.")

    def test_work_left_in_a_closing_record_stays_shown(self):
        for body in (*self.LEFT, *self.SAID_OF_A_PART):
            with self.subTest(body=body):
                self.assertFalse(mem.says_it_ended("note", body, body))
        for mark, body in (("ADV-A", "[이행 2026-12-23] ADV-A PR은 올렸다. 설치 두 대가 남았다."),
                           ("ADV-B", "[이행 2026-12-23] ADV-B 보고서를 냈다. 다만 설치는 감독 몫이다.")):
            _old, new = self.close(body)
            self.assertEqual(self.tags(new), [])
            self.assertIn(mark, self.text())

    def test_only_the_closing_of_a_promise_by_a_plain_record_is_put_aside(self):
        for rtype in ("decision", "user-correction", "convention", "lesson", "feedback", PROMISE, "obligation"):
            with self.subTest(rtype=rtype):
                self.assertEqual(self.tags(self.close(f"해결: {rtype} 표를 고쳤다. 남은 것 없음.", rtype=rtype)[1]), [])
        # What it replaces has to be a promise: a corrected fact stays shown.
        self.assertEqual(self.tags(self.close("해결: 사실 기록을 고쳤다. 남은 것 없음.", old_type="fact")[1]), [])

    def test_the_words_of_an_ending(self):
        for body, ended in (("이행됨(2026-12-16 15:50): 「나중에 한다」던 정리를 했다. 더 볼 것 없음", True),
                            ("해결 확인: 닫힌 화면의 오응답을 고쳤다.\n남은 일은 없다.", True),
                            ("Resolved: the table is redrawn. Nothing left to do.", True),
                            ("[done] table redrawn. No follow-up needed.", True),
                            ("[해결 확인] 알림 중복", False),                     # it does not say so
                            ("표를 다시 그렸다. 남은 것 없음.", False),            # it does not open as an ending
                            ("완료 여부를 물으면 바로 확인한다. 남은 것 없음.", False)):
            with self.subTest(body=body):
                self.assertEqual(mem.says_it_ended("note", body, body), ended)
        # A headline somebody wrote counts too; one taken from the body adds nothing.
        body = "표를 다시 그렸다. 남은 것 없음."
        self.assertTrue(mem.says_it_ended("note", "해결: 표", body))
        self.assertFalse(mem.says_it_ended("note", "해결: 표, 설치 대기", body))

    def test_a_tidy_batch_marks_and_undoes_its_own_endings(self):
        old = self.put("a promise the batch closes", rtype=PROMISE)
        new = self.put("해결: 묶음이 닫은 약속. 남은 것 없음.", rtype="note", tier="working")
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
        campaigns = folder / ".agent_reports/campaigns"
        report = campaigns / "2026-12-01_garden/2026-12-05_seed-list/artifacts/report.md"
        report.parent.mkdir(parents=True)
        report.write_text("")
        locked = folder / ".agent_reports/research"
        locked.mkdir()
        here = lambda body, rtype="artifact-pointer": self.seed(body, tier="durable", rtype=rtype)
        put = lambda body, rtype="artifact-pointer", **kw: self.put(body, rtype=rtype, **kw)  # written elsewhere
        gone = here("정본은 .agent_reports/plans/2026-11-01_old-plan/plan.md에 있다")
        moved = here("보고서 .claude_reports/campaigns/2026-11-30_yard/2026-12-05_seed-list/report.md")
        moved_there = put("옮기기 전 보고서 .claude_reports/campaigns/2026-11-30_yard/2026-12-05_seed-list/report.md")
        clear = {
            "there": here("보고서 .agent_reports/campaigns/2026-12-01_garden/2026-12-05_seed-list/artifacts/report.md"),
            "one of two": here("보고서 .agent_reports/campaigns/2026-12-01_garden/2026-12-05_seed-list/artifacts/report.md와 "
                               ".agent_reports/plans/2026-11-01_b/plan.md", "fact"),
            "a code path git cannot tell about": here("규칙은 tools/removed.py에 있다", "fact"),
            "another machine": here("원본은 moving4:/home/nas/none/set-a.md에 있다"),
            "a home path written elsewhere": put("설정은 ~/.config/none-such/tool.json에 있다"),
            "a home path written here": here("맥북의 ~/hearting-local/none-settings.json에 값이 있다"),
            "a mount path written elsewhere": put("원본은 /home/nas/company-only-share/clearnote/report.md에 있다"),
            "a report written elsewhere": put("보고서는 .agent_reports/campaigns/2026-12-20_mac-only/report.md"),
            "a pattern": here("결과는 .agent_reports/plans/none-*/plan.md 꼴이다"),
            "no folder of that name": here("모델은 vendor/model-3.bin이다", "fact"),
            "closed folder": here("조사 .agent_reports/research/2026-11-02_deep/report.md"),
            "another project": put("정본은 .agent_reports/plans/2026-11-01_x/plan.md", project="git:example.com/other/one"),
            "a rule": here("사용자 결정: 표는 가로로 둔다. 정본 .agent_reports/plans/2026-11-01_old/plan.md", "project"),
            "a convention": here("이름은 .agent_reports/plans/2026-11-01_names/plan.md를 따른다", "convention"),
            "a correction": put("표는 .agent_reports/plans/2026-11-01_t/plan.md처럼", "user-correction"),
            "open work": put("해결: 하나를 고침. 남은 것 없음.", PROMISE),
            "left over": put("해결: 고쳤다. 설치 두 대가 남았다.", "note"),
            "ended, but it does not say nothing is left": put("해결 확인: 화면 오응답", "note"),
            "put aside before": put("해결 확인: 예전 일. 남은 것 없음.", "note", tags=["reach:search-only:done"]),
        }
        done = put("해결 확인: 화면 오응답. 남은 것 없음.", "note")
        locked.chmod(0)
        try:
            items, counts, left = self.listed("--label-root", str(folder.parent))
        finally:
            locked.chmod(0o755)
        self.assertEqual({name for name, rid in clear.items() if rid in items}, set())
        self.assertEqual({name: left.get(rid) for name, rid in clear.items() if rid in left}, {
            "one of two": "some_places_gone", "a rule": "every_place_gone_but_holds_a_rule",
            **dict.fromkeys(("a code path git cannot tell about", "no folder of that name", "another machine", "a home path written elsewhere",
                             "a home path written here", "a mount path written elsewhere", "a report written elsewhere",
                             "closed folder", "another project"), "not_checkable")})
        self.assertEqual({rid: (item["action"], item["reason"]) for rid, item in items.items()}, {
            gone: ("search_only", "gone"), done: ("search_only", "done"),
            moved: ("replace", "gone"), moved_there: ("replace", "gone")})
        self.assertEqual({tuple(items[rid]["new_place"].values()) for rid in (moved, moved_there)}, {(str(report),)})
        self.assertEqual(counts["list"]["replace"], 2)

    def test_a_mount_that_is_not_here_makes_nothing_gone(self):
        sys.path.insert(0, str(ROOT / "tools/memory/measure"))
        import stale_list
        (self.iso.root / "disk").mkdir()
        mounts = tuple(f"{self.iso.root}/{name}/" for name in ("disk", "absent"))
        with mock.patch.object(stale_list, "MOUNTS", mounts):
            self.assertEqual(list(stale_list.look_at([mounts[0] + "team/report.md", mounts[1] + "team/report.md"],
                                                     20).values()), ["unknown", "gone"])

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
