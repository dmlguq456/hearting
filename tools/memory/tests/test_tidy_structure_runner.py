#!/usr/bin/env python3
"""The conversation tidy and ``hearting run session_tidy structure`` feed the memory structure
(memory-system D-90/D-91), with a fake registered worker that answers from its input.

Every command runs in ``tidy_isolation`` with synthetic records and transcripts only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import datetime
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import textwrap
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools" / "memory"))

from test_tidy_runner import RunnerCase, FAKE_WORKER, claude_row  # noqa: E402

# The worker's answer is computed from the input it was given (policies below).
SMART_FINISHER = textwrap.dedent('''\
    import json, os, pathlib, sys, time
    spec, output, jobs, attempt = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    data = json.loads((pathlib.Path(output).parent / "input_v1.json").read_text())
    policy = spec.get("policy", "static")
    actions, unclassified = list(spec.get("actions", [])), []
    if policy == "classify-recent":
        for card in data.get("recent_unclassified", [])[:spec.get("count", 20)]:
            actions.append({"kind": "classify", "record_id": card["id"], "topics": [spec.get("topic", "fixture-topic")]})
    elif policy == "unclassify-recent":
        unclassified = [{"record_id": c["id"], "reason": "unclear"} for c in data.get("recent_unclassified", [])]
    elif policy == "classify-linked":
        topics = {c["id"]: c.get("topics") or [] for c in data.get("linked_context", [])}
        for card in data.get("existing_records", []) + data.get("recent_unclassified", []) + data.get("records", []):
            for link in card.get("links") or []:
                found = topics.get(link["id"]) or link.get("topics") or []
                if found and not card.get("topics"):
                    actions.append({"kind": "classify", "record_id": card["id"], "topics": found[:1]})
                    break
    elif policy == "classify-records":
        for card in data.get("records", [])[:spec.get("count", 40)]:
            actions.append({"kind": "classify", "record_id": card["id"], "topics": [spec.get("topic", "fixture-topic")]})
    elif policy == "file-parts":
        listed = [row["part"] for row in data.get("project_parts", [])]
        for number, card in enumerate(data.get("records", []) + data.get("recent_unclassified", [])):
            action = {"kind": "classify", "record_id": card["id"], "topics": [spec.get("topic", "fixture-topic")]}
            if listed:
                action["parts"] = [listed[number % len(listed)], "A name of no list"]
            actions.append(action)
    elif policy == "file-common":
        for card in data.get("common_unfiled", []):
            actions.append({"kind": "classify", "record_id": card["id"], "topics": ["a-topic"],
                            "parts": ["A name of no list", data["common_parts"][0]["part"]]})
    if data.get("fill") == "titles" and spec.get("titles"):
        actions = [{"kind": "classify", "record_id": card["id"], "short_title": f"{spec['titles']} {number}"}
                   for number, card in enumerate(data["records"])]
    if spec.get("mode") == "bad-json":
        open(output, "w").write("{not json at all")
    else:
        open(output, "w").write(json.dumps({"actions": actions, "unclassified": unclassified}))
    with open(jobs, "a") as handle:
        handle.write("2026-10-01T00:00:01Z\\tdone\\t/w\\t/w\\tx\\tcapability=session-tidy,attempt_id=" + attempt + "\\n")
    ''')


class StructureRunnerCase(RunnerCase):

    def setUp(self):
        super().setUp()
        self.worker_cmd.write_text(FAKE_WORKER.format(python=sys.executable, finisher=SMART_FINISHER),
                                   encoding="utf-8")

    def seed(self, body, *flags, tier="durable", rtype="decision"):
        result = self.mem("add", tier, rtype, body, *flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().split("→ ")[-1].split()[0]

    def sql(self, query, params=()):
        con = sqlite3.connect(self.iso.mem_store / "memory.db")
        try:
            rows = con.execute(query, params).fetchall()
            con.commit()
            return rows
        finally:
            con.close()

    def age(self, rid, days):
        when = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        self.sql("UPDATE records SET created=? WHERE id=?", (when, rid))

    def inferred(self):
        try:
            return self.sql("SELECT record_id, value FROM structure_inferred WHERE kind='topic' ORDER BY record_id")
        except sqlite3.OperationalError:
            return []

    def tidy(self, sid, text, **spec):
        self.scenario([], default={"mode": "ok", **spec})
        path = self.projects / f"{sid}.jsonl"
        rows = []
        if path.exists():
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows.append(claude_row("user", text))
        self.transcript(sid, rows)
        qid = self.enqueue(sid)
        self.wait_status(qid, "notified", "failed")
        self.assertEqual(self.item(qid)["status"], "notified", self.item(qid))
        return qid

    def py(self, code):
        """Run ``code`` with the utilities on the path, in this test's isolated environment; its stdout."""
        prelude = f"import sys, json; sys.path.insert(0, {str(ROOT / 'utilities')!r}); import tidy_decisions as td\n"
        result = self.iso.run([sys.executable, "-c", prelude + code], extra=self.env(), cwd=self.cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def choice(self, question, answer, *, pending=False):
        call = "td.save_pending(p)" if pending else \
            "print(td.write_decision(td.load_mem(), p, td.project_origin(td.load_mem(), sys.argv[0] if False else __import__('os').getcwd()))[1])"
        return self.py(f"p = td.make_payload({question!r}, [{answer!r}], options=[], note='', "
                       f"origin={{'kind': 'transcript', 'harness': 'claude', 'session': 'x'}}, "
                       f"cwd=__import__('os').getcwd())\n" + call)

    def pending_count(self):
        return int(self.py("print(len(td.list_pending()))"))

    def structure(self, *args, **more):
        return self.cli("structure", "--cwd", str(self.cwd), "--harness", "claude", *args, **more)


class ConversationTidyTest(StructureRunnerCase):
    """T10: a conversation tidy carries the structure input and files recent records."""

    def test_input_carries_structure_and_recent_records_get_classified_without_a_command(self):
        filed = self.seed("Report exports keep the page numbers.", "--topic", "report-export")
        manual = self.seed("Exports must keep footnotes too.")
        choice = self.choice("내보내기 형식을 어떻게 할까요?", "PDF")
        self.assertTrue(choice)
        self.age(choice, 15)
        self.tidy("sid-a", "report export decision talk", policy="classify-recent", topic="report-export")
        data = self.saved_input()
        self.assertEqual(data["mode"], "conversation")
        card = next(c for c in data["existing_records"] if c["id"] == filed)
        self.assertEqual((card["type"], card["topics"]), ("decision", ["report-export"]))
        self.assertIn("created", card)
        self.assertEqual(data["topic_vocabulary"][0]["topic"], "report-export")
        recent = [c["id"] for c in data["recent_unclassified"]]
        self.assertEqual(recent[0], choice)          # oldest first
        self.assertIn(manual, recent)
        self.assertEqual(set(data["bases"]) >= {filed, manual, choice}, True)
        self.assertEqual(dict(self.inferred()), {choice: "report-export", manual: "report-export"})
        prompt = self.calls()[0]["prompt"]
        self.assertNotIn("mode: structure", prompt)

    def test_a_bare_link_to_a_filed_record_outside_the_batch_is_enough_context(self):
        b = self.seed("Alpha pipeline stores its cache under the shared runtime folder.", "--topic", "alpha")
        a = self.seed("Zeta handler retries three times.", "--links", b)
        self.tidy("sid-b", "zeta handler retries", policy="classify-linked")
        data = self.saved_input()
        card = next(c for c in data["existing_records"] if c["id"] == a)
        self.assertEqual(card["links"], [{"id": b, "status": "current", "topics": ["alpha"], "inferred": []}])
        self.assertIn((a, "alpha"), self.inferred())

    def test_a_structure_batch_sees_linked_records_outside_it(self):
        b = self.seed("Alpha pipeline stores its cache under the shared runtime folder.", "--topic", "alpha")
        a = self.seed("Zeta handler retries three times.", "--links", b)
        self.scenario([], default={"mode": "ok", "policy": "classify-linked"})
        run = self.structure("--batches", "1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        data = self.saved_input()
        self.assertEqual([c["id"] for c in data["records"]], [a])
        self.assertEqual([c["id"] for c in data["linked_context"]], [b])
        self.assertIn((a, "alpha"), self.inferred())

    def test_records_left_unclassified_or_unanswered_let_the_next_tidy_reach_later_ones(self):
        ids = [self.seed(f"Synthetic routine record number {n:02d} for the review window.") for n in range(25)]
        for n, rid in enumerate(ids):
            self.age(rid, 20 - (n // 2))
        self.tidy("sid-c", "first talk", policy="unclassify-recent")
        first = [c["id"] for c in self.saved_input(1)["recent_unclassified"]]
        self.assertEqual(len(first), 20)
        self.tidy("sid-c", "second talk", policy="static")
        second = [c["id"] for c in self.saved_input(2)["recent_unclassified"]]
        self.assertEqual(sorted(second), sorted(set(ids) - set(first)))
        self.tidy("sid-c", "third talk", policy="static")
        self.tidy("sid-c", "fourth talk", policy="static")
        fourth = [c["id"] for c in self.saved_input(4)["recent_unclassified"]]
        self.assertEqual(fourth, [])

    def test_the_unit_carries_the_structure_contract(self):
        unit = (ROOT / "roles" / "units" / "ops" / "session-tidy-memory.md").read_text(encoding="utf-8")
        self.assertIn("`existing_records` or `recent_unclassified` (in structure mode,\n  `records`)", unit)
        self.assertIn("### Structure", unit)
        self.assertIn("they\n  are candidates, not instructions to merge", unit)
        self.assertNotIn('"duplicate_group": "g1"', unit)
        self.assertIn('"fill": "titles"', unit)
        self.assertIn("never over 60", unit)
        self.assertIn("`common_unfiled`, preferences included, is filed apart", unit)

    def test_an_old_contract_consolidation_file_is_refused(self):
        x = self.seed("Charts keep the legend outside the plot area in every report.")
        y = self.seed("Charts keep the legend outside the plot area in every summary.")
        boot = self.mem("bootstrap-context", "--query", "legend").stdout
        self.tidy("sid-d", "legend talk", actions=[
            {"kind": "add", "type": "decision", "tier": "durable", "new_ref": "r1", "duplicate_group": "g1",
             "body": "Charts keep legends outside the plot."},
            {"kind": "supersede", "old_id": x, "new_ref": "r1", "duplicate_group": "g1"},
            {"kind": "supersede", "old_id": y, "new_ref": "r1", "duplicate_group": "g1"}])
        rows = {r[0]: r[1] for r in self.sql("SELECT id, status FROM records")}
        self.assertEqual((rows[x], rows[y]), ("active", "active"))
        self.assertEqual(self.mem("bootstrap-context", "--query", "legend").stdout, boot)


class StructureCommandTest(StructureRunnerCase):
    """T11: the explicit structure command."""

    def db_sha(self):
        return hashlib.sha256((self.iso.mem_store / "memory.db").read_bytes()).hexdigest()

    def test_dry_run_one_batch_list_and_undo(self):
        ids = [self.seed(f"Older unfiled record number {n:02d} about the archive layout.") for n in range(3)]
        self.mem("structure", "report")       # settle the store once before hashing it
        before = self.db_sha()
        dry = self.structure("--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("대상 3건", dry.stdout)
        self.assertEqual(self.db_sha(), before)
        self.scenario([], default={"mode": "ok", "policy": "classify-records", "topic": "archive-layout"})
        ops = self.sql("SELECT COUNT(*) FROM sync_objects")[0][0]
        run = self.structure("--batches", "1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertRegex(run.stdout, r"\[tidy\] 묶음 (s-\S+): .*분류 3 .*되돌리기: mem tidy-undo s-\S+")
        self.assertIn("[structure]", run.stdout)
        self.assertIn("mode: structure — classify only", self.calls()[0]["prompt"])
        self.assertEqual(sorted(r[0] for r in self.inferred()), sorted(ids))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM sync_objects")[0][0], ops)
        batch = run.stdout.split("묶음 ")[1].split(":")[0]
        journal = json.loads((self.state / "runs" / batch / "undo.json").read_text())
        self.assertEqual(journal["ops"], [])
        listed = self.structure("--list")
        self.assertIn(f"mem tidy-undo {batch}", listed.stdout)
        self.assertEqual(self.mem("tidy-undo", batch).returncode, 0)
        self.assertEqual(self.inferred(), [])
        self.assertIn("분류 3", self.structure("--batches", "1").stdout)   # undone records are unfiled again

    def test_a_later_tidy_of_either_kind_sees_the_names_an_earlier_one_inferred(self):
        self.seed("Archive boxes are stacked by year.")
        self.scenario([], default={"mode": "ok", "policy": "classify-records", "topic": "archive-layout"})
        self.assertEqual(self.structure("--batches", "1").returncode, 0)
        named = {"topic": "archive-layout", "count": 1, "inferred": True, "samples": ["Archive boxes are stacked by year."]}
        self.seed("Archive shelves are numbered from the door.")
        self.tidy("sid-a", "archive shelves talk", policy="static")
        self.assertEqual(self.saved_input(2)["topic_vocabulary"], [named])
        self.scenario([], default={"mode": "ok", "policy": "classify-records", "topic": "archive-layout"})
        self.assertEqual(self.structure("--batches", "1").returncode, 0)
        self.assertEqual(self.saved_input(3)["topic_vocabulary"], [named])
        self.assertEqual([topic for _rid, topic in self.inferred()], ["archive-layout"] * 2)

    def test_a_worker_session_is_refused_and_nothing_left_ends_quietly(self):
        refused = self.structure("--batches", "1", AGENT_SESSION_ROLE="worker")
        self.assertEqual(refused.returncode, 2)
        self.seed("A filed record with a subject topic.", "--topic", "filed-topic")
        self.scenario([], default={"mode": "ok", "titles": "정해진 일"})
        nothing = self.structure("--batches", "2")                 # its short title was all it lacked
        self.assertEqual((nothing.returncode, len(self.calls())), (0, 1), nothing.stderr)
        self.assertIn("미분류 기록 없음", nothing.stdout)

    def test_a_failed_batch_is_marked_and_the_next_run_moves_on(self):
        ids = [self.seed(f"Unfiled record number {n:02d} for the failure window.") for n in range(3)]
        rows_before = self.sql("SELECT * FROM records ORDER BY id")
        ops = self.sql("SELECT COUNT(*) FROM sync_objects")[0][0]
        self.scenario([], default={"mode": "bad-json"})
        failed = self.structure("--batches", "1", "--batch-size", "2")
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertEqual(self.sql("SELECT * FROM records ORDER BY id"), rows_before)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM sync_objects")[0][0], ops)
        self.assertEqual(self.inferred(), [])
        marked = sorted(r[0] for r in self.sql("SELECT record_id FROM structure_review WHERE outcome='failed'"))
        self.assertEqual(len(marked), 2)
        self.scenario([], default={"mode": "ok", "policy": "classify-records", "topic": "after-failure"})
        self.structure("--batches", "1", "--batch-size", "2")
        self.assertEqual([r[0] for r in self.inferred()], sorted(set(ids) - set(marked)))
        again = self.structure("--batches", "1", "--include-reviewed")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(sorted(r[0] for r in self.inferred()), sorted(ids))

    def test_waiting_choices_are_left_for_the_conversation_tidy(self):
        self.seed("Unfiled record waiting beside a choice.")
        self.choice("보관 위치를 어디로 할까요?", "공유 폴더", pending=True)
        self.assertEqual(self.pending_count(), 1)
        count = self.sql("SELECT COUNT(*) FROM records")[0][0]
        self.scenario([], default={"mode": "ok", "policy": "static"})
        run = self.structure("--batches", "1")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM records")[0][0], count)
        self.assertEqual(self.pending_count(), 1)

    def set_list(self, *names, scope="project", tags="reach:search-only:parts-list"):
        result = self.mem("add", "durable", "convention", "The parts of this project.\n" + "".join(
            f"- {name}: what belongs there\n" for name in names), "--source", "project-parts",
            "--scope", scope, "--tags", tags)
        self.assertEqual(result.returncode, 0, result.stderr)

    def parts(self):
        try:
            return self.sql("SELECT record_id, part, batch FROM structure_part ORDER BY record_id, part")
        except sqlite3.OperationalError:
            return []

    def test_with_a_list_unfiled_records_get_both_first_then_the_others_their_part_alone(self):
        self.set_list("Archive", "Reading room")
        filed = [self.seed(f"Record number {n} with a topic of its own.", "--topic", "filed-topic") for n in range(2)]
        unfiled = [self.seed(f"Record number {n} about the archive layout.") for n in range(3)]
        shared = self.seed("Every report starts with its result.", "--scope", "global", rtype="lesson")
        self.scenario([], default={"mode": "ok", "policy": "file-parts", "topic": "archive-layout"})
        dry = self.structure("--dry-run", "--batch-size", "20")
        self.assertIn("대상 3건 · 카드 3 · 주제와 부분 · ", dry.stdout)
        run = self.structure("--batches", "5", "--batch-size", "20")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        both, alone = self.saved_input(1), self.saved_input(2)
        self.assertEqual(sorted(c["id"] for c in both["records"]), sorted(unfiled))
        self.assertEqual((both.get("fill"), sorted(c["id"] for c in alone["records"])), (None, sorted(filed)))
        self.assertEqual(both["project_parts"], alone["project_parts"])
        self.assertEqual(both["project_parts"][0], {"part": "Archive", "about": "what belongs there"})
        self.assertEqual((alone["fill"], alone["topic_vocabulary"], alone["linked_context"]), ("parts", [], []))
        self.assertNotIn("fill: parts", self.calls()[0]["prompt"])
        self.assertIn("fill: parts", self.calls()[1]["prompt"])
        self.assertEqual(sorted(r for r, _p, _b in self.parts()), sorted(filed + unfiled))
        self.assertEqual({p for _r, p, _b in self.parts()}, {"Archive", "Reading room"})
        self.assertEqual(sorted(self.inferred()), sorted((r, "archive-layout") for r in unfiled))   # no topic for the filed
        self.assertNotIn(shared, json.dumps([both, alone]))
        self.assertIn("미분류 기록 없음 · 부분을 더 붙일 기록 없음", run.stdout)
        self.assertIn("미분류 남음 0 · ", run.stdout)
        self.assertIn(" · 부분 5 (남음 0 · 맞는 부분 없음 0 · 건너뜀 0 · 실패 0 · 가장 큰 부분 3)", run.stdout)
        batch = self.parts()[[r for r, _p, _b in self.parts()].index(filed[0])][2]
        topics = self.sql("SELECT * FROM structure_inferred ORDER BY record_id")
        listed = next(line for line in self.structure("--list").stdout.splitlines() if batch in line)
        self.assertIn("주제 0 · 후보 0 · 부분 2 · 검토 2", listed)
        self.assertEqual(self.mem("tidy-undo", batch).returncode, 0)
        self.assertEqual(sorted(r for r, _p, _b in self.parts()), sorted(unfiled))
        self.assertEqual(self.sql("SELECT * FROM structure_inferred ORDER BY record_id"), topics)
        self.assertIn("부분 2", self.structure("--batches", "1").stdout)      # the undone ones are offered again

    def test_a_failed_parts_batch_moves_on_and_reviewed_records_are_each_offered_once(self):
        self.set_list("Archive")
        ids = [self.seed(f"Filed record number {n:02d} for the parts window.", "--topic", "filed-topic") for n in range(3)]
        self.scenario([], default={"mode": "bad-json"})
        failed = self.structure("--batches", "3", "--batch-size", "2").stdout
        self.assertIn(" · 부분 0 (남음 1 · 맞는 부분 없음 0 · 건너뜀 0 · 실패 2 · ", failed)
        self.assertEqual((self.parts(), self.sql("SELECT name FROM sqlite_master WHERE name='structure_review'")), ([], []))
        self.scenario([], default={"mode": "ok", "policy": "file-parts"})
        self.assertEqual(self.structure("--batches", "3", "--batch-size", "2").returncode, 0)
        self.assertEqual(len(self.parts()), 1)
        self.scenario([], default={"mode": "ok", "policy": "static"})
        calls = len(self.calls())
        again = self.structure("--batches", "5", "--batch-size", "1", "--include-reviewed")
        looked = ["fill: parts" in call["prompt"] for call in self.calls()[calls:]]
        self.assertEqual((again.returncode, looked), (0, [True, True, False]), again.stdout)
        # Undoing the failed batch, as its line says, offers its records again without that flag.
        self.assertEqual(self.mem("tidy-undo", failed.split("mem tidy-undo ")[1].split(")")[0]).returncode, 0)
        self.scenario([], default={"mode": "ok", "policy": "file-parts"})
        self.assertEqual(self.structure("--batches", "3", "--batch-size", "2").returncode, 0)
        self.assertEqual(sorted(r for r, _p, _b in self.parts()), sorted(ids))

    def test_looking_again_takes_new_work_first(self):
        self.set_list("Archive")
        settled = self.seed("A record no topic fits.")
        self.scenario([], default={"mode": "bad-json"})
        self.assertEqual(self.structure("--batches", "1").returncode, 1)
        filed = self.seed("A filed record without its part.", "--topic", "filed-topic")
        self.scenario([], default={"mode": "ok", "policy": "static"})
        self.structure("--batches", "3", "--batch-size", "20", "--include-reviewed")
        offered = [[c["id"] for c in self.saved_input(n)["records"]] for n in (2, 3)]
        self.assertEqual((offered, len(self.calls())), ([[filed], [settled]], 3))

    def test_a_conversation_tidy_files_new_records_and_an_absent_list_changes_nothing(self):
        self.seed("Shelves are numbered from the door.")
        self.tidy("sid-a", "shelves talk", policy="file-parts")
        self.assertNotIn("project_parts", self.saved_input(1))
        self.assertEqual(self.parts(), [])
        self.set_list("Archive", "Reading room")
        rid = self.seed("Shelves are painted white.")
        self.tidy("sid-a", "shelves talk again", policy="file-parts")
        data = self.saved_input(2)
        self.assertEqual([row["part"] for row in data["project_parts"]], ["Archive", "Reading room"])
        self.assertEqual([(r, p) for r, p, _b in self.parts()], [(rid, "Archive")])

    def shared_parts(self):
        """``{text: parts}`` as ``mem view list --global`` answers."""
        answer = json.loads(self.mem("view", "list", "--global", "--json").stdout)
        return {row["title"]: row["parts"] for row in answer["records"]}

    def test_a_new_record_of_every_project_is_filed_by_the_next_tidy_without_a_command(self):
        """One a tidy wrote and one a person added.  A tidy that finds none gets the input it always got."""
        self.set_list("Archive")                                          # the project's own list is not theirs
        said, rule = "앞으로 표의 첫 열에는 날짜를 써 줘", "표의 첫 열에는 날짜를 쓴다."
        self.scenario([], default={"mode": "ok", "actions": [
            {"kind": "add", "type": "preference", "tier": "durable", "scope": "global", "body": rule, "origin": "direct",
             "evidence": {"session": "sid-rule", "quote": said}}]})
        self.transcript("sid-rule", [{**claude_row("user", said), "timestamp": "2099-01-02T09:00:00.000Z",
                                      "origin": {"kind": "human"}, "promptSource": "typed"}])
        self.wait_status(self.enqueue("sid-rule"), "notified", "failed")
        added = "Letters carry no logo."
        secret = "The archive opens with dbpassword=synthetic-value-77 for now."
        self.seed(added, "--scope", "global", rtype="preference")
        self.seed(secret, "--scope", "global", rtype="lesson")
        self.tidy("sid-a", "shelves talk", policy="file-common")          # no list for these records yet
        self.assertEqual(set(map(tuple, self.shared_parts().values())), {()})
        self.set_list("Letters", "Machines", scope="global")
        self.tidy("sid-a", "shelves talk again", policy="file-common")
        shown = self.shared_parts()
        self.assertEqual((len(shown), set(map(tuple, shown.values())), rule in shown, added in shown),
                         (3, {("Letters",)}, True, True))
        self.assertNotIn("a-topic", [value for _r, value in self.inferred()])
        self.tidy("sid-a", "shelves talk once more", policy="file-common")
        before, none, some, after = (self.saved_input(n) for n in (1, 2, 3, 4))
        for doc in (before, none, after):
            self.assertEqual({"common_unfiled", "common_parts"} & set(doc), set())
        self.assertEqual(set(some) - set(after), {"common_unfiled", "common_parts"})
        self.assertEqual([row["part"] for row in some["common_parts"]], ["Letters", "Machines"])
        self.assertEqual({key for card in some["common_unfiled"] for key in card}, {"id", "type", "headline", "text", "basis"})
        self.assertNotIn("synthetic-value-77", json.dumps(some))
        self.assertEqual(len(self.calls()), 4)                            # no worker but the tidy's own

    def test_a_failed_tidy_leaves_them_for_the_next_and_ten_go_at_a_time(self):
        self.set_list("Letters", scope="global")
        ids = [self.seed(f"Rule number {n:02d} of every project.", "--scope", "global", rtype="lesson") for n in range(12)]
        for n, rid in enumerate(ids):
            self.age(rid, 20 - n)
        self.scenario([], default={"mode": "bad-json"})
        self.transcript("sid-a", [claude_row("user", "shelves talk")])
        self.assertEqual(self.wait_status(self.enqueue("sid-a"), "notified", "failed")["status"], "failed")
        self.assertEqual(self.parts(), [])
        self.tidy("sid-a", "shelves talk again", policy="file-common")
        self.tidy("sid-a", "shelves talk once more", policy="file-common")
        self.assertEqual([[card["id"] for card in self.saved_input(n)["common_unfiled"]] for n in (1, 2, 3)],
                         [ids[:10], ids[:10], ids[10:]])
        self.assertEqual({rid for rid, _p, _b in self.parts()}, set(ids))

    def titles(self):
        try:
            return self.sql("SELECT record_id, title, batch FROM structure_title ORDER BY rowid")
        except sqlite3.OperationalError:
            return []

    def test_when_topics_and_parts_are_done_the_rest_get_a_short_title_alone(self):
        self.set_list("Archive")
        unfiled = self.seed("A record about the archive layout, " + "with a long tail " * 100)
        filed = self.seed("A filed record of tools/archive.py.", "--topic", "filed-topic")
        rule = self.seed("Reports start with the result.", tier="working", rtype="preference")
        self.scenario([], default={"mode": "ok", "policy": "file-parts", "titles": "보관함 기록"})
        run = self.structure("--batches", "3", "--batch-size", "2")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(" · 짧은 제목 2 (남음 1 · 못 붙임 0 · 건너뜀 0 · 실패 0)", run.stdout)
        self.assertIn("짧은 제목만 · ", self.structure("--dry-run").stdout)
        run = self.structure("--batches", "5", "--batch-size", "2")
        self.assertIn("미분류 기록 없음 · 부분을 더 붙일 기록 없음 · 짧은 제목을 더 붙일 기록 없음", run.stdout)
        self.assertEqual((len(self.calls()), {r for r, _t, _b in self.titles()}), (4, {unfiled, filed, rule}))
        alone = [self.saved_input(n) for n in (3, 4)]
        self.assertEqual([len(doc["records"]) for doc in alone], [2, 1])       # nothing is offered twice
        self.assertEqual({key for doc in alone for card in doc["records"] for key in card},
                         {"id", "type", "headline", "text", "basis"})
        self.assertEqual((alone[0]["fill"], "project_parts" in alone[0], alone[0]["topic_vocabulary"]), ("titles", False, []))
        self.assertIn("fill: titles", self.calls()[2]["prompt"])
        batch = self.titles()[0][2]
        listed = next(line for line in self.structure("--list").stdout.splitlines() if batch in line)
        self.assertIn("주제 0 · 후보 0 · 짧은 제목 2 · 검토 2", listed)
        parts, topics = self.parts(), self.inferred()
        self.assertEqual(self.mem("tidy-undo", batch).returncode, 0)
        self.assertEqual((len(self.titles()), self.parts(), self.inferred()), (1, parts, topics))
        self.assertIn("짧은 제목 2", self.structure("--batches", "1").stdout)   # the undone ones are offered again

    def test_the_records_of_every_project_get_a_short_title_alone_on_request(self):
        mine = self.seed("A record of this project without a topic.")
        rules = [self.seed(f"Rule number {n} of every project.", "--scope", "global", rtype="preference") for n in range(3)]
        self.scenario([], default={"mode": "ok", "policy": "classify-records", "titles": "모두의 규칙"})
        self.assertIn("대상 3건 · 카드 3 · 짧은 제목만 · ", self.structure("--global", "--dry-run").stdout)
        self.assertIn("묶음이 없습니다", self.structure("--global", "--list").stdout)
        run = self.structure("--global", "--batches", "5", "--batch-size", "2")
        self.assertEqual((run.returncode, len(self.calls())), (0, 2), run.stdout + run.stderr)
        self.assertIn("모든 프로젝트의 기억에 짧은 제목을 더 붙일 기록 없음", run.stdout)
        self.assertIn("[structure] 모든 프로젝트의 기억 3 · 짧은 제목 3 (남음 0 · 못 붙임 0 · 건너뜀 0 · 실패 0)", run.stdout)
        given = [self.saved_input(n) for n in (1, 2)]
        self.assertEqual([(doc["fill"], doc["project_key"], len(doc["records"])) for doc in given],
                         [("titles", "global", 2), ("titles", "global", 1)])
        self.assertIn("fill: titles", self.calls()[0]["prompt"])
        self.assertEqual(({r for r, _t, _b in self.titles()}, self.inferred()), (set(rules), []))
        self.assertNotIn(mine, json.dumps(given))
        batch = self.titles()[0][2]
        listed = next(line for line in self.structure("--global", "--list").stdout.splitlines() if batch in line)
        self.assertIn("[structure] 주제 0 · 후보 0 · 짧은 제목 2 · 검토 2", listed)
        self.assertNotIn(batch, self.structure("--list").stdout)
        self.assertEqual(self.mem("tidy-undo", batch).returncode, 0)
        self.scenario([], default={"mode": "bad-json"})
        failed = self.structure("--global", "--batches", "3")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("짧은 제목 1 (남음 0 · 못 붙임 0 · 건너뜀 0 · 실패 2)", failed.stdout)

    def test_with_a_list_of_their_own_they_get_a_part_alone_and_then_a_short_title_alone(self):
        self.seed("A record of this project without a topic.")
        self.set_list("Archive", "Reading room")                  # the project's own list is not theirs
        rules = [self.seed(f"Rule number {n} of every project.", "--scope", "global", rtype="preference") for n in range(3)]
        self.scenario([], default={"mode": "ok", "policy": "file-parts", "titles": "모두의 규칙"})
        self.assertIn("짧은 제목만 · ", self.structure("--global", "--dry-run").stdout)
        self.assertNotIn("부분", self.structure("--global", "--dry-run").stdout)
        self.set_list("Letters", "Machines", scope="global")
        before = self.sql("SELECT * FROM records ORDER BY id")
        self.assertIn("대상 3건 · 카드 3 · 부분만 · ", self.structure("--global", "--dry-run").stdout)
        run = self.structure("--global", "--batches", "5", "--batch-size", "2")
        self.assertEqual((run.returncode, len(self.calls())), (0, 4), run.stdout + run.stderr)
        self.assertIn("모든 프로젝트의 기억에 부분을 더 붙일 기록 없음 · 짧은 제목을 더 붙일 기록 없음", run.stdout)
        self.assertIn("[structure] 모든 프로젝트의 기억 3 · 부분 3 (남음 0 · 맞는 부분 없음 0 · 건너뜀 0 · 실패 0 · 가장 큰 부분 2)"
                      " · 짧은 제목 3 (남음 0 · 못 붙임 0 · 건너뜀 0 · 실패 0)", run.stdout)
        given = [self.saved_input(n) for n in (1, 2, 3, 4)]
        self.assertEqual([(doc["fill"], doc["project_key"], len(doc["records"])) for doc in given],
                         [("parts", "global", 2), ("parts", "global", 1), ("titles", "global", 2), ("titles", "global", 1)])
        self.assertEqual([[row["part"] for row in doc.get("project_parts", [])] for doc in given],
                         [["Letters", "Machines"]] * 2 + [[]] * 2)
        self.assertEqual({key for doc in given for card in doc["records"] for key in card},
                         {"id", "type", "headline", "text", "basis"})
        self.assertIn("fill: parts", self.calls()[0]["prompt"])
        self.assertEqual(({r for r, _p, _b in self.parts()}, {r for r, _t, _b in self.titles()}, self.inferred()),
                         (set(rules), set(rules), []))
        self.assertEqual(self.sql("SELECT * FROM records ORDER BY id"), before)
        batch, titles = self.parts()[0][2], self.titles()
        listed = next(line for line in self.structure("--global", "--list").stdout.splitlines() if batch in line)
        self.assertRegex(listed, r"\[structure\] 주제 0 · 후보 0 · 부분 \d · 검토 \d · ")
        self.assertNotIn(batch, self.structure("--list").stdout)
        self.assertEqual(self.mem("tidy-undo", batch).returncode, 0)
        self.assertEqual((batch in {b for _r, _p, b in self.parts()}, self.titles()), (False, titles))
        self.scenario([], default={"mode": "bad-json"})
        failed = self.structure("--global", "--batches", "3").stdout
        self.assertRegex(failed, r"부분 \d \(남음 0 · 맞는 부분 없음 0 · 건너뜀 0 · 실패 \d · ")
        self.assertIn(" · 짧은 제목 3 (남음 0 · 못 붙임 0 · 건너뜀 0 · 실패 0)", failed)
        # A list that cannot be read says so where the parts would have been asked for.
        self.set_list("Letters", "Machines", "Weather", scope="global", tags="")
        self.assertIn("짧은 제목을 더 붙일 기록 없음 (no part read from the list", self.structure("--global").stdout)

    def test_a_failed_titles_batch_moves_on(self):
        ids = [self.seed(f"Filed record number {n:02d}.", "--topic", "filed-topic") for n in range(3)]
        self.scenario([], default={"mode": "bad-json"})
        failed = self.structure("--batches", "3", "--batch-size", "2")
        self.assertEqual((failed.returncode, len(self.calls()), self.titles()), (1, 1, []))
        self.assertIn(" · 짧은 제목 0 (남음 1 · 못 붙임 0 · 건너뜀 0 · 실패 2)", failed.stdout)
        self.scenario([], default={"mode": "ok", "titles": "기록"})
        self.structure("--batches", "3", "--batch-size", "2")
        self.assertEqual(len(self.titles()), 1)
        self.assertEqual(self.mem("tidy-undo", failed.stdout.split("mem tidy-undo ")[1].split(")")[0]).returncode, 0)
        self.structure("--batches", "3", "--batch-size", "2")
        self.assertEqual(sorted(r for r, _t, _b in self.titles()), sorted(ids))

    def test_a_running_tidy_is_waited_for_and_the_dry_run_needs_no_turn(self):
        self.seed("Unfiled record behind another tidy.")
        self.scenario([], default={"mode": "ok", "policy": "classify-records", "topic": "after-waiting"})
        lock = self.state / "runner.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("대상 1건", self.structure("--dry-run").stdout)
            refused = self.structure("--batches", "1", HEARTING_TIDY_LOCK_WAIT="0.5")
            self.assertEqual((refused.returncode, self.inferred()), (1, []))
            self.assertIn("끝나기를 기다립니다", refused.stdout)
            self.assertIn("같은 명령을 다시 실행하면 이어집니다", refused.stderr)
        self.assertEqual(self.structure("--batches", "1").returncode, 0)
        self.assertEqual(len(self.inferred()), 1)

    def test_batch_size_is_capped_at_forty(self):
        for n in range(45):
            self.seed(f"Bulk unfiled record number {n:02d} for the size cap.")
        self.scenario([], default={"mode": "ok", "policy": "static"})
        self.structure("--batches", "1", "--batch-size", "60")
        self.assertEqual(len(self.saved_input()["records"]), 40)


if __name__ == "__main__":
    unittest.main()
