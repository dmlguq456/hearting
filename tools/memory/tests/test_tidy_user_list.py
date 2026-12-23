#!/usr/bin/env python3
"""A list the user chose from becomes rules every project gets, in one batch that one undo takes back
(memory-system D-89, D-97).  Synthetic records in a throwaway store; three project folders share it.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import sqlite3
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from test_tidy_common_rules import (  # noqa: E402
    CommonRuleCase, LATER, MEM, ROOT, SAID, SAID_LATER, STOP, claude)
import structure  # noqa: E402

ANSWER = {"question": "S4:0123abcd", "date": "2026-12-24"}
MAIN = "창을 닫기 전에 저장한 것을 확인한다."
EVERYONE = "표의 첫 열에는 언제나 날짜를 쓴다."
FIELD = "실험 표에는 단위를 함께 적는다."
LOOKUP = "그림 파일의 이름에는 만든 날을 넣는다."
MARK = "reach:search-only:"
SAID_ON = "2026-12-02T12:00:00+09:00"


def rule(body, *topics, origin="direct", **more):
    return {"kind": "add", "body": body, "origin": origin, "said": SAID_ON, "topics": list(topics), **more}


class ListCase(CommonRuleCase):

    def setUp(self):
        super().setUp()
        self.third = self.iso.root / "third"
        self.third.mkdir()

    def reach(self, rid, **more):
        db = sqlite3.connect(f"file:{self.iso.mem_store / 'memory.db'}?mode=ro", uri=True)
        try:
            return {"kind": "reach", "record_id": rid, "basis": structure.record_basis(db, rid), **more}
        finally:
            db.close()

    def write(self, batch, *actions, **more):
        file = self.iso.root / f"{batch}.list.json"
        file.write_text(json.dumps({"schema_version": 1, "mode": "user-list", "batch_id": batch, "answer": ANSWER,
                                    "actions": list(actions), **more}, ensure_ascii=False), encoding="utf-8")
        return ["tidy-apply", str(file), "--cwd", str(self.here)]

    def choose(self, batch, *actions, **more):
        self.mem(*self.write(batch, *actions, **more))
        return self.result(batch)

    def here_and_there(self):
        """Old records of two projects and three shared ones, as they stood before any list."""
        old = [self.seed("user-correction", "이 표는 첫 열에 날짜를 쓰라고 했다", "--topic", "tables", scope="project"),
               self.seed("feedback", "실험 표에 단위가 빠졌다는 지적", scope="project"),
               self.seed("user-correction", "다른 폴더에서도 날짜를 첫 열에", scope="project")]
        self.mem("reattribute", old[2], cwd=self.there, ok=False)
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            con.execute("UPDATE records SET cwd_origin='-somewhere-else' WHERE id=?", (old[2],))
        shared = [self.seed("user-correction", "창을 닫을지 두 번 묻지 않는다", "--topic", "windows"),
                  self.seed("lesson", "같은 표를 두 번 재면 값이 다르다"),
                  self.seed("feedback", "이 폴더의 화면 이야기일 뿐이다")]
        bystander = self.seed("user-correction", "목록에 없는 교정은 그대로다")
        return old, shared, bystander

    def everything(self):
        """Every column of every record, its label rows and the local classification."""
        with sqlite3.connect(f"file:{self.iso.mem_store / 'memory.db'}?mode=ro", uri=True) as con:
            tables = {name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            rest = {name: sorted(con.execute(f"SELECT * FROM {name}")) for name in
                    ("record_topics", "structure_inferred", "structure_review", "structure_part") if name in tables}
        return self.records(), rest

    def full_list(self, old, shared):
        return [rule(MAIN, "audience:main"), rule(EVERYONE, "audience:all"),
                rule(FIELD, "field:lab", origin="observed"), rule(LOOKUP, search_only="lookup"),
                *(self.reach(rid, search_only="promoted") for rid in old),
                self.reach(shared[0], topics=["audience:main"]),
                self.reach(shared[1], topics=["field:lab"], type="preference"),
                self.reach(shared[2], topics=["repo:git:example.com/one/project"])]


class ReachesEveryProjectTest(ListCase):

    def test_a_chosen_rule_is_in_every_projects_summary_worker_text_and_search(self):
        old, shared, _other = self.here_and_there()
        got = self.choose("a", *self.full_list(old, shared))
        self.assertEqual((len(got["added"]), len(got["common"]), len(got["reached"]), got["skipped"]), (4, 4, 6, []))
        for cwd in (self.here, self.there, self.third):
            with self.subTest(cwd.name):
                start = self.mem("inject", cwd=cwd).stdout
                always = start.split("## Always shown")[1].split("\n## ")[0]
                self.assertEqual([body in always for body in (MAIN, EVERYONE, "창을 닫을지")], [True] * 3)
                self.assertNotIn(LOOKUP, start)
                lab = self.mem("bootstrap-context", "--topic", "field:lab", cwd=cwd).stdout
                self.assertEqual([body in lab for body in (EVERYONE, FIELD, "같은 표를 두 번", MAIN, LOOKUP)],
                                 [True, True, True, False, False])
                self.assertNotIn(FIELD, self.mem("bootstrap-context", "--topic", "field:docs", cwd=cwd).stdout)
                self.assertRegex(self.mem("recall", "그림 파일의 이름", cwd=cwd).stdout, r"그림 파일.*search only: lookup")
                self.assertNotIn("이 폴더의 화면", start + lab)                   # one project's story left the others
        rows = {row["body"]: row for row in self.common().values()}
        self.assertEqual({body: json.loads(rows[body]["links"])[0] for body in (MAIN, FIELD)},
                         {MAIN: "evidence:question:S4:0123abcd@2026-12-24", FIELD: "approval:question:S4:0123abcd@2026-12-24"})
        self.assertIn("preference-said:2026-12-02T03:00:00.000Z", json.loads(rows[MAIN]["tags"]))
        self.assertEqual({row["headline"] for body, row in rows.items() if body in (MAIN, EVERYONE, FIELD, LOOKUP)},
                         {MAIN, EVERYONE, FIELD, LOOKUP})

    def test_an_old_record_is_shown_only_by_search_and_says_why(self):
        old, shared, _other = self.here_and_there()
        self.assertIn("이 표는 첫 열에", self.mem("inject").stdout)
        self.choose("a", *self.full_list(old, shared))
        self.assertNotIn("이 표는 첫 열에", self.mem("inject").stdout)
        for args in (("recall", "이 표는 첫 열에 날짜를"), ("recall", "이 표는 첫 열에 날짜를", "--full"),
                     ("recall", "", "--topic", "tables")):
            self.assertRegex(self.mem(*args).stdout, rf"{old[0]}.*search only: promoted")
        hits = json.loads(self.mem("recall", "이 표는 첫 열에 날짜를", "--json").stdout)["results"]
        self.assertEqual({hit["id"]: hit.get("search_only") for hit in hits}[old[0]], "promoted")
        self.assertIn(MARK + "promoted", self.mem("show", old[0]).stdout)

    def test_the_records_for_everyone_leave_a_place_for_this_works_own(self):
        self.choose("a", *(rule(f"모두가 받는 규칙 {n}번이다. 늘 이렇게 한다.", "audience:all") for n in range(3)),
                    rule(FIELD, "field:lab"))
        bodies = [line for line in self.mem("bootstrap-context", "--topic", "field:lab").stdout.splitlines()
                  if line.startswith("## [")]
        self.assertEqual((len(bodies), "field:lab" in bodies[3]), (4, True))


class OnlyTheListTest(ListCase):

    def test_nothing_outside_the_list_changes_and_one_undo_puts_all_of_it_back(self):
        old, shared, bystander = self.here_and_there()
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            structure.ensure_tables(con)
            con.execute("INSERT INTO structure_inferred(record_id,kind,value,value_key,batch,project_key,mode,basis,created) "
                        "VALUES(?,'topic','표','표','earlier','p','structure',?,'2026-12-01')",
                        (old[0], structure.record_basis(con, old[0])))
        before, classified = self.everything()
        got = self.choose("a", *self.full_list(old, shared))
        now, after = self.everything()
        changed = {rid: {name for name in row if row[name] != now[rid][name]} for rid, row in before.items()}
        self.assertEqual(changed, {**{rid: {"tags"} for rid in old}, shared[0]: {"topics"}, bystander: set(),
                                   shared[1]: {"topics", "type"}, shared[2]: {"topics"}})
        self.assertEqual(set(now) - set(before), set(got["added"]))
        self.assertEqual(after["structure_inferred"], classified["structure_inferred"])
        self.assertEqual(json.loads(now[shared[0]]["topics"]), ["windows", "audience:main"])
        self.assertIn("10", self.mem("tidy-undo", "a").stdout)
        now, after = self.everything()
        self.assertEqual({rid: row for rid, row in now.items() if rid in before}, before)
        self.assertEqual({row["status"] for rid, row in now.items() if rid in got["added"]}, {"superseded"})
        self.assertEqual(self.records("status='active' AND type!='tidy-undo'"), before)
        self.assertEqual({name: [row for row in rows if row[0] in before] for name, rows in after.items()}, classified)
        self.assertEqual(self.choose("a", *self.full_list(old, shared))["skipped"], [])   # chosen again, it applies again
        self.mem("tidy-undo", "a")
        self.assertEqual(self.records("status='active' AND type!='tidy-undo'"), before)

    def test_an_entry_that_no_longer_holds_is_left_out_with_its_reason(self):
        old, shared, _other = self.here_and_there()
        actions = self.full_list(old, shared)
        self.mem("supersede", old[0], "--by", old[1])
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            con.execute("UPDATE records SET body=body||' (고침)' WHERE id=?", (shared[0],))
            con.execute("UPDATE records SET delivery_state='pending' WHERE id=?", (shared[2],))
        self.seed("preference", EVERYONE)
        before = self.records()
        got = self.choose("a", *actions, {**self.reach(shared[1], search_only="gone"), "record_id": "lesson_gone_000000"})
        self.assertEqual([(entry["index"], entry["reason"]) for entry in got["skipped"]],
                         [(1, "duplicate"), (4, "inactive"), (7, "target-changed"), (9, "pending-protected"),
                          (10, "nonexistent")])
        now = self.records()
        self.assertEqual([now[rid] == before[rid] for rid in (old[0], shared[0], shared[2])], [True] * 3)

    def test_only_a_lesson_becomes_a_preference(self):
        kinds = ("lesson", "교훈", "user-correction", "feedback", "decision", "preference")
        ids = [self.seed(kind, f"종류가 저마다 다른 {n}번째 기록이다") for n, kind in enumerate(kinds)]
        before = self.records()
        got = self.choose("a", *(self.reach(rid, topics=["field:lab"], type="preference") for rid in ids))
        now = self.records()
        self.assertEqual([(entry["index"], entry["reason"]) for entry in got["skipped"]],
                         [(n, "not-a-lesson") for n in (2, 3, 4)])
        self.assertEqual([now[rid] for rid in ids[2:5]], [before[rid] for rid in ids[2:5]])   # not even the label
        self.assertEqual([now[rid]["type"] for rid in (*ids[:2], ids[5])], ["preference"] * 3)
        self.mem("tidy-undo", "a")
        self.assertEqual(self.records(), before)

    def test_a_list_of_marks_alone_needs_no_rule(self):
        done = [self.seed("unresolved-obligation", "끝난 약속 하나를 적어 둔 기록", scope="project"),
                self.seed("artifact-pointer", "없어진 자리를 가리키는 기록", scope="project")]
        before = self.records()
        got = self.choose("marks", self.reach(done[0], search_only="done"), self.reach(done[1], search_only="gone"))
        self.assertEqual((got["reached"], got["added"]), (done, []))
        self.assertNotIn("끝난 약속", self.mem("inject").stdout)
        self.mem("tidy-undo", "marks")
        self.assertEqual(self.records(), before)                                       # no marker is needed either


class WhoMayApplyTest(ListCase):

    def refused(self, argv, **extra):
        before = self.everything() if self.records() else None
        done = self.mem(*argv, ok=False, **extra)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        if before:
            self.assertEqual(self.everything(), before)
        self.assertFalse((self.runs / "x").exists())
        return done.stderr

    def test_the_tidy_worker_can_not_write_through_a_list(self):
        old, _shared, _other = self.here_and_there()
        mark = self.reach(old[0], search_only="promoted")
        path, sid, _doc = self.assemble([claude("좋아 그렇게 해")])
        # The runner always applies with the input it read, and a list takes none.
        self.assertIn("no input", self.refused([*self.write("x", rule(MAIN, "audience:main")), "--input", str(path)]))
        # A worker's own shell is no user's session.
        for extra in ({"AGENT_SESSION_ROLE": "worker"}, {"AGENT_DISPATCH_CHILD": "1"}, {"AGENT_DISPATCH_DEPTH": "2"}):
            self.assertIn("own session", self.refused(self.write("x", rule(MAIN, "audience:main")), **extra))
        # The words of a list inside a tidy batch: the user's answer is no ground there.
        before = self.records()
        by_answer = {"kind": "add", "type": "preference", "tier": "durable", "scope": "global", "body": MAIN,
                     "answer": ANSWER, "topics": ["audience:main"]}
        got = self.apply(path, "tidy", [
            mark, rule(EVERYONE, "audience:all"), {**by_answer, "origin": "direct", "evidence": ANSWER},
            {**by_answer, "origin": "observed", "approval": {"session": sid, "quote": "좋아 그렇게 해"}}])
        self.assertEqual((got["common"], got["reached"], self.common().keys() - before.keys()), ([], [], set()))
        self.assertEqual(self.records()[old[0]], before[old[0]])
        self.assertEqual(got["rejected"][0], {"index": 0, "kind": "reach", "reason": "unknown-kind:reach"})

    def test_the_runner_gives_a_workers_actions_their_own_mode(self):
        code = ("import json, pathlib, sys, types\nsys.path.insert(0, sys.argv[1])\nimport session_tidy_runner as runner\n"
                "folder = pathlib.Path(sys.argv[2])\n"
                "runner.validate_actions(folder, 'b', types.SimpleNamespace(exchange=None, digest='d', allowed_ids=set()))\n"
                "print(json.loads((folder / 'actions.json').read_text())['mode'])")
        folder = self.runs / "b"
        folder.mkdir(parents=True)
        (folder / "actions.json").write_text(json.dumps({"mode": "user-list", "answer": ANSWER,
                                                         "actions": [rule(MAIN, "audience:main")]}), encoding="utf-8")
        done = self.iso.run([sys.executable, "-c", code, str(ROOT / "utilities"), str(folder)], cwd=self.here)
        self.assertEqual(done.stdout.strip(), "conversation", done.stderr)

    def test_a_list_that_is_not_whole_writes_nothing(self):
        rid = self.seed("user-correction", "창을 닫을지 두 번 묻지 않는다")
        good = rule(MAIN, "audience:main")
        for name, actions, more in (
                ("no answer", [good], {"answer": None}), ("no date", [good], {"answer": {"question": "S4:0123abcd"}}),
                ("nothing", [], {}), ("a kind of the worker's", [good, {"kind": "supersede", "old_id": rid, "body": MAIN}], {}),
                ("a field nobody reads", [{**good, "scope": "project"}], {}), ("a plain topic", [rule(MAIN, "windows")], {}),
                ("no origin", [{**good, "origin": "guess"}], {}), ("a time without a zone", [{**good, "said": "2026-12-02"}], {}),
                ("no time", [{**good, "said": None}], {}),
                ("the same words twice", [good, rule(MAIN.upper(), "audience:all")], {}),
                ("one record twice", [self.reach(rid, search_only="a"), self.reach(rid, topics=["field:lab"])], {}),
                ("no change", [self.reach(rid)], {}), ("another type", [self.reach(rid, type="lesson")], {}),
                ("a sentence for a reason", [self.reach(rid, search_only="이제 안 봄")], {}),
                ("a record nobody read", [{**self.reach(rid, search_only="a"), "basis": ""}], {})):
            with self.subTest(name):
                self.refused(self.write("x", *actions, **more))

    def test_a_list_never_joins_another_tidys_batch(self):
        self.tidy("a", [claude(SAID)])
        before = self.records()
        self.assertEqual(self.mem(*self.write("a", rule(MAIN, "audience:main")), ok=False).returncode, 2)
        self.assertEqual(self.records(), before)


class LaterWritesTest(ListCase):

    def test_undo_takes_back_the_batch_and_leaves_what_was_written_since(self):
        old, shared, _other = self.here_and_there()
        got = self.choose("a", *self.full_list(old, shared))
        main, everyone, field, lookup = got["added"]
        self.mem("reinforce", old[0])                                                   # somebody met it again
        self.choose("b", self.reach(old[1], search_only="gone"), self.reach(shared[0], topics=["field:plan"]))
        path, sid, doc = self.assemble([claude(SAID_LATER + " 표의 첫 열 날짜", "2099-01-02T09:00:00.000Z")], cwd=self.there)
        self.assertIn(everyone, [row["id"] for row in doc["common_rules"]])
        self.apply(path, "later", [{**self.rule(sid, LATER, SAID_LATER), "kind": "supersede", "old_id": everyone}],
                   cwd=self.there)
        self.assertEqual(self.common()[everyone]["body"], LATER)
        told = self.mem("tidy-undo", "a").stdout
        self.assertEqual([word in told for word in ("9건", "1건은 그대로")], [True, True], told)
        now = self.records()
        self.assertEqual((now[everyone]["status"], now[everyone]["body"]), ("active", LATER))   # the user's later words
        self.assertEqual({now[rid]["status"] for rid in (main, field, lookup)}, {"superseded"})
        self.assertEqual((json.loads(now[old[0]]["tags"]), now[old[0]]["strength"]), ([], 2))
        self.assertEqual(json.loads(now[old[1]]["tags"]), [MARK + "gone"])                      # the other list's mark
        self.assertEqual(json.loads(now[shared[0]]["topics"]), ["windows", "field:plan"])
        self.mem("tidy-undo", "b")
        now = self.records()
        self.assertEqual((now[old[1]]["tags"], json.loads(now[shared[0]]["topics"])), ("[]", ["windows"]))

    def test_a_mark_a_closing_already_carries_is_not_the_lists_to_take_back(self):
        """``mem supersede`` marks the record that closed a promise by itself; a list may reach the same record."""
        closing = []
        for n in range(2):
            promise = self.seed("unresolved-obligation", f"표 {n}번의 단위를 맞추기로 했다", scope="project")
            closing.append(self.seed("artifact-pointer", f"[이행 2026-12-24] 표 {n}번의 단위를 맞췄다. 남은 것 없음.", scope="project"))
            self.mem("supersede", promise, "--by", closing[n])
        before = self.records()
        self.assertEqual([json.loads(before[rid]["tags"]) for rid in closing], [[MARK + "done"]] * 2)
        got = self.choose("a", self.reach(closing[0], search_only="promoted", topics=["field:lab"]),
                          self.reach(closing[1], search_only="done"))
        self.assertEqual((got["reached"], [(entry["index"], entry["reason"]) for entry in got["skipped"]]),
                         ([closing[0]], [(1, "unchanged")]))
        now = self.records()
        self.assertEqual([json.loads(now[rid]["tags"]) for rid in closing],
                         [[MARK + "done", MARK + "promoted"], [MARK + "done"]])
        self.assertRegex(self.mem("recall", "표 0번의 단위를 맞췄다").stdout, rf"{closing[0]}.*search only: done, promoted")
        self.mem("tidy-undo", "a")
        self.assertEqual(self.records(), before)

    def test_a_record_with_unsettled_variants_waits_and_the_rest_goes_back(self):
        old, shared, _other = self.here_and_there()
        actions = self.full_list(old, shared)
        self.choose("a", *actions)

        def disputed(rid):
            with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
                op, project = con.execute("SELECT op_id, project_key FROM sync_frontier WHERE record_id=?", (rid,)).fetchone()
                con.execute("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id,variant_bytes) "
                            "VALUES(?,?,?,'t',?)", (project, rid, op, b"{}"))
        disputed(old[0])
        done = self.mem("tidy-undo", "a", ok=False)
        self.assertEqual((done.returncode, old[0] in done.stdout), (1, True), done.stdout + done.stderr)
        rows = self.records()
        self.assertEqual([MARK in rows[rid]["tags"] for rid in old], [True, False, False])
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            con.execute("DELETE FROM sync_conflicts")
        self.mem("tidy-undo", "a")
        self.assertNotIn(MARK, self.records()[old[0]]["tags"])
        disputed(old[0])
        self.assertEqual([(entry["index"], entry["reason"]) for entry in self.choose("a", *actions)["skipped"]],
                         [(4, "conflict")])

    def test_a_list_or_an_undo_that_stopped_midway_goes_on_with_the_same_command(self):
        old, shared, _other = self.here_and_there()
        before = self.records()
        actions = self.full_list(old, shared)
        stop = ("real, left = {target}, [{after}]\n"
                "def stop(*a, **k):\n    left[0] -= 1\n    if left[0] < 0: os._exit(75)\n    return real(*a, **k)\n"
                "{target} = stop")
        for after in (0, 1, 2, 5, 7, 9):                      # between the write and the journal's word on it, each kind
            with self.subTest(after=after):
                batch = f"cut-{after}"
                argv = self.write(batch, *actions)
                patch = stop.format(target="tidy_apply.Journal.done", after=after)
                cut = self.iso.run([sys.executable, "-c", STOP, MEM, patch, *argv], cwd=self.here)
                self.assertEqual(cut.returncode, 75, cut.stderr)
                self.mem(*argv)
                marked = [rid for rid, row in self.records("status='active'").items() if MARK + "promoted" in row["tags"]]
                self.assertEqual((sorted(marked), len(self.common())), (sorted(old), 4 + 4))
                patch = stop.format(target="tidy_apply._undo_reach" if after < 5 else "tidy_apply._takedown", after=after % 4)
                cut = self.iso.run([sys.executable, "-c", STOP, MEM, patch, "tidy-undo", batch], cwd=self.here)
                self.assertEqual(cut.returncode, 75, cut.stderr)
                self.mem("tidy-undo", batch)
                self.assertEqual(self.records("status='active' AND type!='tidy-undo'"), before)

    CUTS = {"the journal's first word": "real = tidy_apply.Journal.intent\n"
                                        "def stop(self, **op):\n    real(self, **op); os._exit(75)\n"
                                        "tidy_apply.Journal.intent = stop",
            "its plan": "mem.write_record = lambda *a, **k: os._exit(75)",
            "a busy store": "import sqlite3\n"
                            "def busy(*a, **k): raise sqlite3.OperationalError('database is locked')\n"
                            "mem.write_preference = busy"}

    def test_a_step_cut_before_its_write_never_claims_what_the_next_run_writes(self):
        old, _shared, _other = self.here_and_there()
        before = self.records()
        actions = [rule(MAIN, "audience:main"), rule(FIELD, "field:lab"), self.reach(old[0], search_only="promoted")]
        for again in (False, True):                           # the batch's first apply, and one after its own undo
            for n, (name, patch) in enumerate(self.CUTS.items()):
                with self.subTest(name, again=again):
                    batch = f"gap-{n}-{again}"
                    argv = self.write(batch, *actions)
                    if again:
                        self.mem(*argv)
                        self.mem("tidy-undo", batch)
                    cut = self.iso.run([sys.executable, "-c", STOP, MEM, patch, *argv], cwd=self.here)
                    self.assertIn(cut.returncode, (75, 1), cut.stderr)
                    self.assertEqual(self.records("status='active' AND type!='tidy-undo'"), before)   # nothing was written
                    self.mem(*argv)
                    self.assertEqual(len(self.common()), 4 + 2)
                    told = self.mem("tidy-undo", batch).stdout
                    self.assertEqual((" 3건" in told, "그대로" in told), (True, False), told)
                    self.assertEqual(self.records("status='active' AND type!='tidy-undo'"), before)
                    self.assertNotIn(MAIN, self.mem("inject", cwd=self.there).stdout)

    def test_a_step_that_can_not_be_decided_stays_open_for_the_undo(self):
        old, _shared, _other = self.here_and_there()
        before = self.records()
        argv = self.write("a", rule(MAIN, "audience:main"), self.reach(old[0], search_only="promoted"))
        cut = self.iso.run([sys.executable, "-c", STOP, MEM, self.CUTS["its plan"], *argv], cwd=self.here)
        self.assertEqual(cut.returncode, 75, cut.stderr)
        journal = self.runs / "a" / "undo.json"
        (step,) = json.loads(journal.read_text(encoding="utf-8"))["ops"]
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:      # another machine's variants of that rule
            op, project = con.execute("SELECT op_id, project_key FROM sync_frontier WHERE record_id=?", (old[1],)).fetchone()
            con.execute("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id,variant_bytes) VALUES(?,?,?,'t',?)",
                        (project, "preference_variant_000000", op, ('{"source":"%s"}\n' % step["source"]).encode()))
        self.mem(*argv)
        self.assertEqual([entry["reason"] for entry in self.result("a")["skipped"]], ["preference-conflict"])
        states = [op["state"] for op in json.loads(journal.read_text(encoding="utf-8"))["ops"]]
        self.assertEqual(states, ["intent", "dropped", "done"])
        self.assertEqual(self.mem("tidy-undo", "a", ok=False).returncode, 1)
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            con.execute("DELETE FROM sync_conflicts")
        self.mem("tidy-undo", "a")
        self.assertEqual(self.records("type!='tidy-undo'"), before)

    def test_a_failure_in_the_middle_is_told_and_the_same_command_goes_on(self):
        old, shared, _other = self.here_and_there()
        argv = self.write("a", *self.full_list(old, shared))
        patch = ("real = tidy_apply._set_reach\n"
                 f"def fail(mem, rid, *a, **k):\n    if rid == {old[1]!r}: raise OSError('disk')\n    return real(mem, rid, *a, **k)\n"
                 "tidy_apply._set_reach = fail")
        cut = self.iso.run([sys.executable, "-c", STOP, MEM, patch, *argv], cwd=self.here)
        self.assertEqual((cut.returncode, "disk" in cut.stdout), (1, True), cut.stderr)
        self.mem(*argv)
        self.assertEqual(self.result("a")["status"], "applied")
        self.assertEqual(sum(MARK + "promoted" in row["tags"] for row in self.records().values()), 3)


if __name__ == "__main__":
    unittest.main()
