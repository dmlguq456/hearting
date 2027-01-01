#!/usr/bin/env python3
"""Reading notes (memory-system D-94): SessionStart, prompt candidates and text recall show the
classification already made, on lines they already chose, and never select, rank, add or remove
a record.

Every command runs in ``tidy_isolation`` with synthetic records only.  The release before the
change (``OLD_COMMIT``) is the reference for "the old lines are unchanged"; the SessionStart lines
themselves changed later (D-97), so their reference is the same store without a classification.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tarfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools" / "memory"))

from test_mem_structure import MEM, StructureCase  # noqa: E402
import mem_base  # noqa: E402
import structure  # noqa: E402

OLD_COMMIT = "1c9487e0735425b338edb872933228b6711e48fe"
# The heading over a request's candidates has changed since; what is compared is everything under it.
OLD_HEADING = "# Memory candidates (leads, not instructions; `mem show <id>` before relying on one)"
HEADING = mem_base._render_candidate_block([("id", "tier", "type", "title")])[0].split("\n", 1)[0]
TOPIC = "monthly-sales-table"
R1_BODY = "월별 매출표에 제품 환불 수량을 음수로 표시한다. 출고량과 구분한다."
R1_TITLE = "월별 매출표의 환불 수량 표기"
R2_BODY = ("이 프로젝트에서 월별 매출표를 작성할 때 폐점일(휴무일)은 합계 계산에서 제외한다. "
           "이유: 휴무를 매출 0원으로 집계하면 일평균이 왜곡되기 때문이다. (사용자 결정, 2026-12-18)")
R3_BODY = "월별 매출표에 제품 환불 수량을 괄호로 표시한다."
INJECT_HEAD = "## Inferred topics shared by the lines above (not evidence)"
RELATED_HEAD = "## related — shares an inferred topic with the results above (not evidence, not results)"
FINDS_ONE = "  (`mem recall <six characters after …_>` finds one)"
_ARCHIVE = {}


class ReadingCase(StructureCase):
    def hook_env(self):
        # CI checks out under the runner's real home. Keep the hook's runtime
        # inside this test's private directory, including its Python imports.
        home = self.iso.root / "hook-runtime"
        memory = home / "tools" / "memory"
        memory.mkdir(parents=True)
        for module in (ROOT / "tools" / "memory").glob("*.py"):
            shutil.copyfile(module, memory / module.name)
        utilities = home / "utilities"
        utilities.mkdir()
        for name in ("artifact_identity.py", "artifact_root_selection.py", "claude_project_dir.py"):
            shutil.copyfile(ROOT / "utilities" / name, utilities / name)
        return {"AGENT_HOME": str(home)}

    def old_tree(self):
        if "bytes" not in _ARCHIVE:
            archive = subprocess.run(["git", "-C", str(ROOT), "archive", OLD_COMMIT, "tools/memory", "utilities",
                                      "tools/i18n", "capabilities/session-tidy.md"], capture_output=True, timeout=120)
            _ARCHIVE["bytes"] = archive.stdout if archive.returncode == 0 else None
            _ARCHIVE["error"] = archive.stderr.decode(errors="replace")[:120]
        if _ARCHIVE["bytes"] is None:
            self.skipTest("base commit not available: " + _ARCHIVE["error"])
        target = self.iso.root / "old"
        if not target.exists():
            target.mkdir()
            with tarfile.open(fileobj=io.BytesIO(_ARCHIVE["bytes"])) as tar:
                tar.extractall(target, filter="data")
        return target / "tools" / "memory" / "mem.py"

    def old(self, *args, extra=None):
        return self.mem(*args, mem=self.old_tree(), extra=extra)

    def approved_case(self):
        """The approved preview's three records: R1 replaces R3; R1 and R2 share an inferred topic;
        R2 holds R1 as an inferred candidate."""
        r1 = self.seed(R1_BODY, "--headline", R1_TITLE)
        r2 = self.seed(R2_BODY)
        r3 = self.seed(R3_BODY)
        self.ok("supersede", r3, "--by", r1)
        self.classify_many({r1: [TOPIC], r2: [TOPIC]}, candidates={r2: [r1]})
        return r1, r2, r3

    def classify_many(self, topics_by_id, candidates=None, batch=None):
        candidates = candidates or {}
        actions = [{"kind": "classify", "record_id": rid, "topics": list(topics),
                    "candidates": list(candidates.get(rid, ()))} for rid, topics in topics_by_id.items()]
        ids = list(topics_by_id) + [c for cs in candidates.values() for c in cs]
        doc, batch = self.apply(actions, self.input_doc(existing=list(dict.fromkeys(ids))), batch=batch)
        self.assertEqual(sorted(doc["classified"]), sorted(topics_by_id), doc)
        return batch

    def infer(self, rid, topic, project=None, batch="sql-batch"):
        """Write one valid inferred topic row directly (models a row the fence must keep out)."""
        con = self.db()
        try:
            structure.ensure_tables(con)
            basis = structure.record_basis(con, rid)
            con.execute(f"INSERT OR IGNORE INTO {structure.INFERRED_TABLE} VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (rid, "topic", " ".join(topic.split()), structure.topic_key(topic), batch,
                         project or self.pkey(), "structure", basis, None, "2026-12-18T00:00:00.000000Z"))
            con.commit()
        finally:
            con.close()

    def events(self, name):
        path = self.iso.xdg_state / "agent-memory" / "recall-events.jsonl"
        if not path.exists():
            return []
        return [e for e in (json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line)
                if e.get("event") == name]

    def damage_classification(self):
        """A classification table the new reads cannot query (no ``basis`` column)."""
        self.sql(f"ALTER TABLE {structure.INFERRED_TABLE} RENAME TO broken_inferred")
        self.sql(f"CREATE TABLE {structure.INFERRED_TABLE} (record_id TEXT, kind TEXT, value TEXT, value_key TEXT, "
                 "batch TEXT, project_key TEXT)")
        self.sql(f"INSERT INTO {structure.INFERRED_TABLE} SELECT record_id, kind, value, value_key, batch, "
                 "project_key FROM broken_inferred")

    @staticmethod
    def note_lines(text, prefix):
        return [line for line in text.splitlines() if line.startswith(prefix)]


class SessionStartNotesTest(ReadingCase):
    """SessionStart: inferred topics shared by the shown lines, never a bullet, never a record line."""

    def inject(self, runner, extra=None):
        result = runner("inject", extra=extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def plain(self, extra=None):
        """The same store's summary with no classification at all: the reference its notes add to."""
        self.sql(f"ALTER TABLE {structure.INFERRED_TABLE} RENAME TO set_aside")
        try:
            return self.inject(self.mem, extra)
        finally:
            self.sql("ALTER TABLE set_aside RENAME TO " + structure.INFERRED_TABLE)

    def test_shared_inferred_topic_is_named_once_after_the_shown_lines(self):
        self.approved_case()
        before = self.plain()
        old_event = self.events("session-inject")[-1]["injected_ids"]
        after = self.inject(self.mem)
        new_event = self.events("session-inject")[-1]["injected_ids"]
        note = [INJECT_HEAD, f"  {TOPIC}: 2 of the lines above", ""]
        lines = after.splitlines()
        at = lines.index(INJECT_HEAD)
        self.assertEqual(lines[at:at + 3], note)
        self.assertEqual("\n".join(lines[:at] + lines[at + 3:]), before.rstrip("\n"))
        self.assertEqual(new_event, old_event)
        self.assertNotIn("mem ", "\n".join(lines[at:at + 3]))

    def test_notes_do_not_count_against_the_bullet_limit(self):
        # Seven, not eight: open work leaves a line free, so other durable records are shown too (D-97).
        work = [self.seed(f"Working note {n} on the build matrix.", tier="working") for n in range(7)]
        durable = [self.seed(f"Durable rule {n} for the release train.") for n in range(4)]
        # A cleanup signal, one more bullet: a durable near-duplicate pair.
        twin = self.seed("Durable rule twin for the release train (written apart).")
        self.sql("UPDATE records SET body=? WHERE id=?", ("Durable rule 0 for the release train.", twin))
        # Four durable lines are shown of five; three of them hold the topic, so two or three share it.
        self.classify_many({**{rid: ["build-matrix"] for rid in work[:3]},
                            **{rid: ["release-train"] for rid in durable[1:4]}})
        extra = {"MEM_INJECT_MAX_CHARS": "100000"}
        before = self.plain(extra)
        after = self.inject(self.mem, extra)
        self.assertNotIn("Some session-start memory was omitted", after)
        bullets_old = [line for line in before.splitlines() if line.startswith("- ")]
        bullets_new = [line for line in after.splitlines() if line.startswith("- ")]
        self.assertEqual(bullets_new, bullets_old)
        self.assertLessEqual(len(bullets_new), 20)
        self.assertEqual(len([b for b in bullets_new if "near-dup" in b]), 1, after)
        notes = [line for line in after.splitlines()[after.splitlines().index(INJECT_HEAD) + 1:]
                 if line.startswith("  ") and line.endswith("of the lines above")]
        self.assertEqual(len(notes), 2, after)
        self.assertEqual(notes[0], "  build-matrix: 3 of the lines above")
        self.assertRegex(notes[1], r"^  release-train: [23] of the lines above$")

    def test_a_topic_held_by_one_shown_line_adds_nothing(self):
        r1 = self.seed(R1_BODY, "--headline", R1_TITLE)
        self.seed(R2_BODY)
        self.classify_many({r1: [TOPIC]})
        self.assertEqual(self.inject(self.mem), self.plain())

    def test_later_authored_topic_no_longer_counts_as_shared_inference(self):
        r1, r2, _ = self.approved_case()
        self.ok("add", "durable", "decision", R1_BODY, "--headline", R1_TITLE, "--topic", TOPIC)
        after = self.inject(self.mem)
        self.assertCountEqual(self.events("session-inject")[-1]["injected_ids"], [r1, r2])
        self.assertNotIn(INJECT_HEAD, after)

    def test_a_member_left_out_by_the_cap_does_not_count(self):
        self.approved_case()
        extra = {"MEM_INJECT_MAX_DURABLE": "1"}
        after = self.inject(self.mem, extra)
        self.assertNotIn(INJECT_HEAD, after)
        self.assertEqual(after, self.plain(extra))

    def test_no_room_drops_the_note_first(self):
        r1 = self.seed("Release notes list every changed command, its new flags, its removed flags and the "
                       "migration step a reader needs, in the order the changes landed.")
        r2 = self.seed("Release notes keep a short summary paragraph above the list so a reader who only "
                       "skims still learns the one change that breaks an existing script.")
        self.seed("Release checks run the whole suite twice, once on the oldest supported interpreter and once "
                  "on the newest, before a tag is pushed to the shared remote.")
        self.classify_many({r1: ["release-notes"], r2: ["release-notes"]})
        full = self.plain({"MEM_INJECT_MAX_CHARS": "100000"}).rstrip("\n")
        note = f"{INJECT_HEAD}\n  release-notes: 2 of the lines above\n"
        self.assertGreater(len(full) + len(note), 400)
        self.assertGreaterEqual(len(full), 400)
        snug = str(len(full) + len(note) - 1)   # the plain block fits, the note does not
        self.assertEqual(self.inject(self.mem, {"MEM_INJECT_MAX_CHARS": snug}),
                         self.plain({"MEM_INJECT_MAX_CHARS": snug}))
        roomy = str(len(full) + len(note) + 1)
        self.assertIn(INJECT_HEAD, self.inject(self.mem, {"MEM_INJECT_MAX_CHARS": roomy}))
        cut = str(len(full) - 1)                # the plain block is already cut
        after = self.inject(self.mem, {"MEM_INJECT_MAX_CHARS": cut})
        self.assertNotIn(INJECT_HEAD, after)
        self.assertEqual(after, self.plain({"MEM_INJECT_MAX_CHARS": cut}))

    def test_fenced_stale_and_undone_classification_add_nothing(self):
        r1, r2, _r3 = self.approved_case()
        pkey = self.pkey()
        setups = {
            "pending": ("UPDATE records SET delivery_state='pending' WHERE id=?", "UPDATE records SET delivery_state='ordinary' WHERE id=?"),
            "conflict": ("INSERT INTO sync_conflicts(project_key, record_id, op_id, diagnostic_id) VALUES ('" + pkey + "',?,'op-1','d-1')",
                         "DELETE FROM sync_conflicts WHERE record_id=?"),
            "fingerprint": ("UPDATE records SET body=body||' (edited)' WHERE id=?",
                            "UPDATE records SET body=replace(body,' (edited)','') WHERE id=?"),
        }
        for name, (break_it, mend_it) in setups.items():
            with self.subTest(setup=name):
                self.sql(break_it, (r2,))
                try:
                    self.assertNotIn(INJECT_HEAD, self.inject(self.mem))
                finally:
                    self.sql(mend_it, (r2,))
                self.assertIn(INJECT_HEAD, self.inject(self.mem))
        # Another project's or the global copy of the same classification is not this project's.
        self.sql(f"UPDATE {structure.INFERRED_TABLE} SET project_key='git:example.com/other/repo' WHERE record_id=?",
                 (r2,))
        self.assertNotIn(INJECT_HEAD, self.inject(self.mem))
        self.sql(f"UPDATE {structure.INFERRED_TABLE} SET project_key=? WHERE record_id=?", (pkey, r2))
        self.assertIn(INJECT_HEAD, self.inject(self.mem))
        batches = [row[0] for row in self.sql(f"SELECT DISTINCT batch FROM {structure.INFERRED_TABLE}")]
        for batch in batches:
            self.ok("tidy-undo", batch, "--classification-only")
        self.assertNotIn(INJECT_HEAD, self.inject(self.mem))
        self.assertEqual(self.inject(self.mem), self.plain())
        self.assertTrue(r1)

    def test_unreadable_classification_keeps_the_summary(self):
        self.approved_case()
        self.damage_classification()
        self.assertEqual(self.inject(self.mem), self.plain())

    def test_hook_json_carries_the_same_block(self):
        self.approved_case()
        plain = self.inject(self.mem).rstrip("\n")
        payload = json.dumps({"session_id": "hook-s1", "source": "startup", "cwd": str(self.proj)})
        result = self.iso.run([sys.executable, str(MEM), "inject", "--hook"], input=payload, cwd=self.proj)
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context, plain)
        self.assertIn(f"  {TOPIC}: 2 of the lines above", context)


class CandidateNotesTest(ReadingCase):
    """Prompt candidates: confirmed history and inferred topics under lines already chosen."""

    def cand(self, runner, prompt="매출표 환불 표시", *more, extra=None):
        result = runner("candidates", prompt, *more, extra=extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.replace(OLD_HEADING, HEADING, 1) if runner == self.old else result.stdout

    def test_shown_candidate_gets_confirmed_history_and_inferred_topic(self):
        r1, _r2, r3 = self.approved_case()
        before = self.cand(self.old, "매출표 환불 표시", "--session-id", "old-s", "--limit", "3")
        old_event = self.events("candidate-probe")[-1]
        after = self.cand(self.mem, "매출표 환불 표시", "--session-id", "new-s", "--limit", "3")
        new_event = self.events("candidate-probe")[-1]
        lines = after.splitlines()
        at = lines.index(f"- [durable/decision] {r1}: {R1_TITLE}")
        self.assertEqual(lines[at + 1:at + 3], ["  confirmed: replaces 1 earlier decision",
                                                f"  inferred topic (not evidence): {TOPIC}"])
        self.assertEqual(self.note_lines(after, "- ["), self.note_lines(before, "- ["))
        self.assertEqual([l for l in lines if not l.startswith("  confirmed: ") and not l.startswith("  inferred topic")],
                         before.splitlines())
        self.assertNotIn(r3, after)
        self.assertNotIn(R3_BODY, after)
        self.assertNotIn("mem recall", "\n".join(lines[1:]))
        self.assertEqual(new_event["result_ids"], old_event["result_ids"])
        self.assertEqual(new_event["suppressed_count"], old_event["suppressed_count"])
        self.assertEqual(new_event["output_utf8_bytes"], len(after.rstrip("\n").encode("utf-8")))

    def test_later_authored_topic_leaves_history_and_other_inferences(self):
        r1, _r2, _r3 = self.approved_case()
        self.infer(r1, "quarterly ledger")
        self.ok("add", "durable", "decision", R1_BODY, "--headline", R1_TITLE, "--topic", TOPIC.upper())
        lines = self.cand(self.mem, "환불", "--session-id", "later", "--limit", "1").splitlines()
        at = lines.index(f"- [durable/decision] {r1}: {R1_TITLE}")
        self.assertEqual(lines[at + 1:at + 3], ["  confirmed: replaces 1 earlier decision",
                                                "  inferred topic (not evidence): quarterly ledger"])

    def test_notes_fit_in_the_byte_budget_history_first(self):
        r1, _r2, _r3 = self.approved_case()
        base = self.cand(self.old, "매출표 환불 표시", "--session-id", "", "--limit", "1").rstrip("\n")
        confirmed = "\n  confirmed: replaces 1 earlier decision"
        topic = f"\n  inferred topic (not evidence): {TOPIC}"
        size = len(base.encode("utf-8"))
        # The old renderer needs one byte past the text for its own line break.
        cases = {size + 1: base, size + len(confirmed.encode()) - 1: base,
                 size + len(confirmed.encode()): base + confirmed,
                 size + len((confirmed + topic).encode()) - 1: base + confirmed,
                 size + len((confirmed + topic).encode()): base + confirmed + topic}
        for budget, expected in cases.items():
            with self.subTest(budget=budget):
                got = self.cand(self.mem, "매출표 환불 표시", "--session-id", "", "--limit", "1",
                                "--max-bytes", str(budget)).rstrip("\n")
                self.assertEqual(got, expected)
                self.assertLessEqual(len(got.encode("utf-8")), budget)
        # A tight budget that only cuts the old title still never cuts a note or the candidate line.
        tight = size - 3
        got = self.cand(self.mem, "매출표 환불 표시", "--session-id", "", "--limit", "1", "--max-bytes", str(tight))
        self.assertEqual(got, self.cand(self.old, "매출표 환불 표시", "--session-id", "", "--limit", "1",
                                        "--max-bytes", str(tight - len(HEADING) + len(OLD_HEADING))))
        del r1

    def test_a_candidate_shown_before_gets_no_note_again(self):
        self.approved_case()
        for runner, sid in ((self.old, "old-again"), (self.mem, "new-again")):
            self.cand(runner, "매출표 환불 표시", "--session-id", sid)
        old_first, new_first = self.events("candidate-probe")[-2:]
        second_old = self.cand(self.old, "매출표 환불 표시", "--session-id", "old-again")
        second_new = self.cand(self.mem, "매출표 환불 표시", "--session-id", "new-again")
        old_second, new_second = self.events("candidate-probe")[-2:]
        self.assertEqual(second_new, second_old)
        self.assertNotIn("confirmed:", second_new)
        self.assertNotIn("inferred topic", second_new)
        self.assertEqual(new_second["suppressed_count"], old_second["suppressed_count"])
        self.assertEqual(new_first["result_ids"], old_first["result_ids"])

    def test_history_counts_only_fenced_earlier_records(self):
        r1, _r2, r3 = self.approved_case()
        r4 = self.seed("월별 매출표에 제품 환불 수량을 빨간 글씨로 표시한다.")
        self.ok("supersede", r4, "--by", r1)
        probe = ("매출표 환불 표시", "--session-id", "", "--limit", "1")
        self.assertEqual(self.cand(self.mem, *probe), "", "one that took over two of its own type is no candidate (D-102)")
        self.sql("UPDATE records SET type='lesson' WHERE id=?", (r4,))
        self.assertIn("  confirmed: replaces 2 earlier records", self.cand(self.mem, *probe))
        for name, (break_it, mend_it) in {
                "pending": ("UPDATE records SET delivery_state='pending' WHERE id=?",
                            "UPDATE records SET delivery_state='ordinary' WHERE id=?"),
                "flagged": ("UPDATE records SET injection_flag=1 WHERE id=?",
                            "UPDATE records SET injection_flag=0 WHERE id=?"),
                "other-project": ("UPDATE records SET cwd_origin='git:example.com/other/repo' WHERE id=?",
                                  f"UPDATE records SET cwd_origin='{self.pkey()}' WHERE id=?")}.items():
            with self.subTest(setup=name):
                self.sql(break_it, (r4,))
                try:
                    out = self.cand(self.mem, *probe)
                    self.assertIn("  confirmed: replaces 1 earlier decision", out)
                    self.assertNotIn(r4, out)
                finally:
                    self.sql(mend_it, (r4,))
        self.sql("UPDATE records SET injection_flag=1 WHERE id IN (?,?)", (r3, r4))
        self.assertNotIn("confirmed:", self.cand(self.mem, *probe))

    def test_global_candidate_gets_no_note(self):
        self.seed("이 프로젝트에만 있는 평범한 기록 하나를 남겨 둔다.")
        old = self.seed("전역 매출표 규칙: 모든 프로젝트의 매출표에서 환불 수량은 음수로 쓴다.", "--scope", "global")
        new = self.seed("전역 매출표 규칙: 모든 프로젝트의 매출표에서 환불 수량은 음수로 쓰고 괄호를 쓰지 않는다.",
                        "--scope", "global")
        self.ok("supersede", old, "--by", new)
        self.infer(new, TOPIC)
        out = self.cand(self.mem, "전역 매출표 규칙", "--session-id", "", "--limit", "1")
        self.assertIn(new, out)
        self.assertNotIn("confirmed:", out)
        self.assertNotIn("inferred topic", out)
        self.assertEqual(out, self.cand(self.old, "전역 매출표 규칙", "--session-id", "", "--limit", "1"))

    def test_body_opt_in_keeps_the_body_line_above_the_notes(self):
        rows = [("rid_a_aaaaaa", "durable", "decision", "Title A"), ("rid_b_bbbbbb", "durable", "decision", "Title B")]
        lead = "A lead body for A that is long enough to earn its own line under the candidate."
        text, shown = mem_base._render_candidate_block(rows, 600, body=("rid_a_aaaaaa", lead))
        self.assertEqual(shown, 2)
        notes = {"rid_a_aaaaaa": {"topics": [("alpha", "alpha")], "replaces": (1, "decision")},
                 "rid_b_bbbbbb": {"topics": [("beta", "beta"), ("gamma", "gamma"), ("delta", "delta")],
                                  "replaces": (0, "")}}
        got = mem_base._annotate_candidate_block(text, rows, notes, 600).splitlines()
        self.assertEqual(got[1:5], ["- [durable/decision] rid_a_aaaaaa: Title A", "  > " + lead,
                                    "  confirmed: replaces 1 earlier decision", "  inferred topic (not evidence): alpha"])
        self.assertEqual(got[5:], ["- [durable/decision] rid_b_bbbbbb: Title B",
                                   "  inferred topic (not evidence): beta, gamma"])
        self.assertEqual([l for l in got if not l.startswith(("  confirmed", "  inferred"))], text.splitlines())

    def test_notes_hold_no_command_and_no_cut_topic(self):
        long_topic = "t" + "-".join(["salesledger"] * 5)[:59]
        self.assertEqual(len(long_topic), 60)
        self.assertEqual(structure.topic_problem(long_topic), "")
        r1 = self.seed(R1_BODY, "--headline", R1_TITLE)
        self.classify_many({r1: [long_topic]})
        line = f"  inferred topic (not evidence): {long_topic}"
        base = self.cand(self.old, "매출표 환불 표시", "--session-id", "", "--limit", "1").rstrip("\n")
        for budget in range(len(base.encode()) + len(line) - 3, len(base.encode()) + len(line) + 2):
            with self.subTest(budget=budget):
                out = self.cand(self.mem, "매출표 환불 표시", "--session-id", "", "--limit", "1",
                                "--max-bytes", str(budget)).rstrip("\n")
                extra = out.splitlines()[len(base.splitlines()):]
                self.assertIn(extra, ([], [line]))
                self.assertNotIn("mem ", "\n".join(extra))
        self.assertEqual(structure.display_topic("x" * 61), "")
        self.assertEqual(structure.display_topic("a\x1b[31mb\u2028c"), "a [31mb c")

    def test_unreadable_classification_keeps_the_candidates(self):
        r1, _r2, _r3 = self.approved_case()
        self.damage_classification()
        before = self.cand(self.old, "매출표 환불 표시", "--session-id", "old-d", "--limit", "3")
        old_event = self.events("candidate-probe")[-1]
        after = self.cand(self.mem, "매출표 환불 표시", "--session-id", "new-d", "--limit", "3")
        new_event = self.events("candidate-probe")[-1]
        self.assertEqual(after, before)
        self.assertNotIn("inferred topic", after)
        self.assertEqual((new_event["event"], new_event["result_ids"]), (old_event["event"], old_event["result_ids"]))
        receipts = self.iso.xdg_state / "agent-memory" / "recall-opportunities"
        kept = [json.loads(p.read_text(encoding="utf-8"))["result_ids"] for p in sorted(receipts.glob("*.json"))]
        self.assertEqual(kept, [[r1], [r1]])

    def test_worker_session_gets_nothing(self):
        self.approved_case()
        payload = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "매출표 환불 표시",
                              "cwd": str(self.proj), "session_id": "worker-s"})
        hook = ROOT / "hooks" / "mem-recall-inject.sh"
        home = self.hook_env()
        worker = self.iso.run(["bash", str(hook)], input=payload, cwd=self.proj,
                              extra={**home, "AGENT_SESSION_ROLE": "worker"})
        self.assertEqual((worker.returncode, worker.stdout), (0, ""))
        main = self.iso.run(["bash", str(hook)], input=payload, cwd=self.proj, extra=home)
        self.assertIn("confirmed: replaces 1 earlier decision", main.stdout)


class RecallRelatedTest(ReadingCase):
    """Text recall: the results first, then a separate related section."""

    def recall(self, runner, *args, extra=None):
        result = runner("recall", *args, extra=extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_results_come_first_and_related_follows(self):
        r1, r2, _r3 = self.approved_case()
        before = self.recall(self.old, "휴무일", "--no-touch")
        after = self.recall(self.mem, "휴무일", "--no-touch")
        self.assertTrue(after.startswith(before), after)
        self.assertEqual(after[len(before):].splitlines(), [
            RELATED_HEAD, f"  [durable/project/decision] …_{r1[-6:]} · {TOPIC}: {R1_TITLE}", FINDS_ONE])
        tail = after[len(before):]
        self.assertNotIn(r1, tail)
        self.assertNotIn(R1_BODY, tail)
        self.assertIn(r2, before)

    def test_an_auto_title_is_hidden_and_the_code_finds_the_record(self):
        r1, r2, _r3 = self.approved_case()
        after = self.recall(self.mem, "환불", "--no-touch")
        tail = after.split(RELATED_HEAD, 1)[1]
        self.assertIn(f"  [durable/project/decision] …_{r2[-6:]} · {TOPIC} (title from the body; not shown)", tail)
        middle = r2.split("_")[1]
        for hidden in (R2_BODY[:20], middle, r2, "폐점일"):
            self.assertNotIn(hidden, tail)
        found = self.recall(self.mem, r2[-6:], "--no-touch")
        self.assertIn(r2, found.split(RELATED_HEAD)[0])
        self.assertIn(r1, after.split(RELATED_HEAD)[0])

    def rows_about(self, *members):
        """``{id: what its related line says after the topic}`` of ``members``, found from one result."""
        finder = self.seed(f"폐점일을 뺀 합계의 기준 {self.counter}: 찾는말{self.counter}.")
        topic, query = f"closing-days-{self.counter}", f"찾는말{self.counter}"
        for rid in (finder, *members):
            self.infer(rid, topic)
        tail = self.recall(self.mem, query, "--no-touch").split(RELATED_HEAD, 1)[1].splitlines()
        said = {line.split("…_")[1][:6]: line.split(f" · {topic}", 1)[1] for line in tail if line.startswith("  [")}
        self.assertEqual(set(said), {rid[-6:] for rid in members}, tail)
        self.counter += 1
        return {rid: said[rid[-6:]] for rid in members}

    def give_short(self, titles):
        doc = {**self.input_doc(records=list(titles), mode="structure"), "fill": "titles"}
        result, _batch = self.apply([{"kind": "classify", "record_id": rid, "short_title": title}
                                     for rid, title in titles.items()], doc)
        self.assertEqual(result["titles"], len(titles), result)

    @staticmethod
    def choice(question, answers):
        import tidy_decisions
        return tidy_decisions.decision_body(tidy_decisions.make_payload(question, answers, cwd="/synthetic"))

    def test_a_line_says_the_answer_then_the_written_title_then_the_short_one(self):
        question = "매출표의 휴무일 칸을 어떻게 둘까요? 지금은 모든 휴무일이 매출 0원으로 적혀서 하루 평균이 실제보다 낮게 나옵니다"
        answered = self.seed(self.choice(question, ["빈칸으로 둔다"]), "--headline", "결정: 휴무일 칸 → 빈칸으로 둔다")
        written = self.seed(R1_BODY, "--headline", R1_TITLE)
        short = self.seed("tools/ledger/closing.py 는 폐점일 행을 건너뛴다.")
        bare = self.seed("tools/ledger/header.py 는 머리 행을 두 번 읽는다.")
        self.give_short({answered: "휴무일 칸의 모양", written: "환불 표기", short: "폐점일을 합계에서 빼는 곳"})
        self.assertEqual(self.rows_about(answered, written), {
            answered: f": [결정] 고른 답: 빈칸으로 둔다 — 질문: {question[:40].rstrip()}", written: f": {R1_TITLE}"})
        self.assertEqual(self.rows_about(short, bare), {
            short: ": 폐점일을 합계에서 빼는 곳 (inferred title)", bare: " (title from the body; not shown)"})

    def test_a_decision_without_a_chosen_answer_takes_the_other_titles(self):
        plain = self.seed("[결정] 매출표의 글꼴은 말로 정했다\n\n출처: 대화", "--headline", "매출표 글꼴 정한 것")
        none = self.seed(self.choice("매출표의 색을 정할까요?", []))
        bare = self.seed(self.choice("매출표의 너비를 정할까요?", []))
        self.give_short({none: "매출표 색은 아직"})
        self.assertEqual(self.rows_about(plain, none, bare), {
            plain: ": 매출표 글꼴 정한 것", none: ": 매출표 색은 아직 (inferred title)",
            bare: " (title from the body; not shown)"})

    def test_a_short_title_of_an_earlier_text_is_not_shown(self):
        rid = self.seed("tools/ledger/total.py 는 합계를 두 번 센다.")
        self.give_short({rid: "합계를 두 번 세는 곳"})
        self.assertEqual(self.rows_about(rid), {rid: ": 합계를 두 번 세는 곳 (inferred title)"})
        self.sql("UPDATE records SET body=body||' (고침)' WHERE id=?", (rid,))
        self.assertEqual(self.rows_about(rid), {rid: " (title from the body; not shown)"})

    def test_json_topic_all_and_global_scope_are_unchanged(self):
        self.approved_case()
        for args in (("휴무일", "--json", "--no-touch"), ("휴무일", "--topic", TOPIC, "--no-touch"),
                     ("--topic", TOPIC, "--no-touch"), ("휴무일", "--all", "--no-touch"),
                     ("휴무일", "--scope", "global", "--no-touch")):
            with self.subTest(args=args):
                self.assertEqual(self.recall(self.mem, *args), self.recall(self.old, *args))

    def test_tier_filter_applies(self):
        r1, r2, _r3 = self.approved_case()
        w = self.seed("월별 매출표 작업 메모: 환불 열 위치 확인 중.", "--headline", "환불 열 위치 메모", tier="working")
        self.classify_many({w: [TOPIC]})
        durable = self.recall(self.mem, "휴무일", "--tier", "durable", "--no-touch")
        self.assertIn(f"…_{r1[-6:]}", durable)
        self.assertNotIn(f"…_{w[-6:]}", durable)
        anyone = self.recall(self.mem, "휴무일", "--no-touch")
        self.assertIn("[working/project/", anyone.split(RELATED_HEAD)[1])
        self.assertIn(r2, durable.split(RELATED_HEAD)[0])

    def test_related_records_are_not_touched_or_logged(self):
        r1, r2, _r3 = self.approved_case()
        self.sql("UPDATE records SET last_accessed='2000-01-01' WHERE id=?", (r1,))
        self.recall(self.old, "휴무일")
        old_event = self.events("explicit-recall")[-1]
        after = self.recall(self.mem, "휴무일")
        new_event = self.events("explicit-recall")[-1]
        self.assertIn(RELATED_HEAD, after)
        self.assertEqual(self.row(r1)["last_accessed"], "2000-01-01")
        for key in ("accessed_ids", "result_count"):
            self.assertEqual(new_event[key], old_event[key])
        self.assertEqual(new_event["accessed_ids"], [r2])

    def test_fence_keeps_out_hidden_and_stale_members(self):
        _r1, r2, _r3 = self.approved_case()
        pkey = self.pkey()
        hidden = {}
        for name in ("pending", "flagged", "expired", "conflict", "fingerprint", "superseded", "other", "global",
                     "undone"):
            hidden[name] = self.seed(f"숨겨야 할 매출표 기록 {name} 입니다.", "--headline", f"숨김 {name}")
        self.classify_many({hidden["undone"]: [TOPIC]}, batch="undo-me")
        for name, rid in hidden.items():
            if name not in ("undone", "global", "other"):
                self.infer(rid, TOPIC)
        self.sql("UPDATE records SET delivery_state='pending' WHERE id=?", (hidden["pending"],))
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (hidden["flagged"],))
        self.sql("UPDATE records SET tier='working', expires='2000-01-01' WHERE id=?", (hidden["expired"],))
        self.sql("INSERT INTO sync_conflicts(project_key, record_id, op_id, diagnostic_id) VALUES (?,?,?,?)",
                 (pkey, hidden["conflict"], "op-1", "d-1"))
        self.sql("UPDATE records SET body=body||' (고침)' WHERE id=?", (hidden["fingerprint"],))
        self.ok("supersede", hidden["superseded"], "--by",
                self.seed("숨긴 매출표 기록을 대체한 새 기록이며 주제는 따로 없다."))
        self.sql("UPDATE records SET cwd_origin='git:example.com/other/repo' WHERE id=?", (hidden["other"],))
        self.infer(hidden["other"], TOPIC, project="git:example.com/other/repo")
        self.infer(hidden["other"], TOPIC)
        self.sql("UPDATE records SET scope='global' WHERE id=?", (hidden["global"],))
        self.infer(hidden["global"], TOPIC)
        self.ok("tidy-undo", "undo-me", "--classification-only")
        after = self.recall(self.mem, "휴무일", "--no-touch")
        tail = after.split(RELATED_HEAD, 1)[1]
        for name, rid in hidden.items():
            with self.subTest(hidden=name):
                self.assertNotIn(rid[-6:], tail)
                self.assertNotIn(f"숨김 {name}", tail)
        self.assertNotIn("more under", tail)
        visible = [self.seed(f"보여도 되는 매출표 기록 {n}.", "--headline", f"보임 {n}") for n in range(4)]
        for rid in visible:
            self.infer(rid, TOPIC)
        tail = self.recall(self.mem, "휴무일", "--no-touch").split(RELATED_HEAD, 1)[1]
        self.assertEqual(len([l for l in tail.splitlines() if l.startswith("  [")]), 3)
        self.assertIn("  (+2 more under the same topics; list them with `mem topics <topic>`)", tail)
        self.assertIn(r2, after.split(RELATED_HEAD)[0])

    def test_no_results_or_no_classification_adds_nothing(self):
        r1 = self.seed(R1_BODY, "--headline", R1_TITLE)
        r2 = self.seed(R2_BODY)
        for args in (("휴무일", "--no-touch"), ("없는낱말", "--no-touch")):
            with self.subTest(args=args):
                self.assertEqual(self.recall(self.mem, *args), self.recall(self.old, *args))
        self.classify_many({r1: [TOPIC], r2: [TOPIC]})
        self.assertIn(RELATED_HEAD, self.recall(self.mem, "휴무일", "--no-touch"))
        self.assertEqual(self.recall(self.mem, "없는낱말", "--no-touch"),
                         self.recall(self.old, "없는낱말", "--no-touch"))
        self.damage_classification()
        self.assertEqual(self.recall(self.mem, "휴무일", "--no-touch"), self.recall(self.old, "휴무일", "--no-touch"))

    def test_an_id_without_a_code_is_only_counted(self):
        r1, _r2, _r3 = self.approved_case()
        cols = [row[1] for row in self.sql("PRAGMA table_info(records)")]
        picked = ", ".join("?" if c == "id" else c for c in cols)
        self.sql(f"INSERT INTO records({', '.join(cols)}) SELECT {picked} FROM records WHERE id=?",
                 ("decision_handwritten-id", r1))
        self.sql("UPDATE records SET headline='손으로 쓴 다른 제목', updated='2000-01-01T00:00:00' WHERE id=?",
                 ("decision_handwritten-id",))
        self.infer("decision_handwritten-id", TOPIC)
        tail = self.recall(self.mem, "휴무일", "--no-touch").split(RELATED_HEAD, 1)[1]
        self.assertIn(f"…_{r1[-6:]}", tail)
        self.assertNotIn("handwritten", tail)
        self.assertIn("  (+1 more under the same topics; list them with `mem topics <topic>`)", tail)

    def test_later_authored_topic_cannot_seed_related_suggestions(self):
        r1, r2, _ = self.approved_case()
        self.ok("add", "durable", "decision", R1_BODY, "--headline", R1_TITLE, "--topic", TOPIC)
        result = self.recall(self.mem, "환불", "--no-touch")
        self.assertIn(r1, result)
        self.assertNotIn(RELATED_HEAD, result)
        # The other record still has an inference and can find the authored member.
        other = self.recall(self.mem, "휴무일", "--no-touch")
        self.assertIn(r2, other)
        self.assertIn(f"…_{r1[-6:]} · {TOPIC}", other.split(RELATED_HEAD, 1)[1])

    def test_authored_topic_spacing_from_the_seed_is_found(self):
        seed = self.seed("분기 매출 요약은 표 아래에 쓴다.", "--topic", "monthly  sales")
        member = self.seed("분기 매출 표는 열 너비를 고정한다.", "--headline", "매출 표 열 너비", "--topic", "monthly  sales")
        self.assertIn("monthly  sales", self.row(member)["topics"])
        self.infer(seed, "monthly sales")
        self.assertNotIn(RELATED_HEAD, self.recall(self.mem, "요약은", "--no-touch"))
        # A separate result supplies the inference, the first supplies the original spelling.
        other = self.seed("연간 매출 요약은 부록에서 따로 설명한다.")
        self.infer(other, "monthly sales")
        tail = self.recall(self.mem, "요약은", "--no-touch").split(RELATED_HEAD, 1)[1]
        self.assertIn(f"…_{member[-6:]} · monthly sales: 매출 표 열 너비", tail)


class RuntimeParityTest(ReadingCase):
    """The same notes reach Claude, Codex and OpenCode through their real entry shapes."""

    def test_three_runtimes_receive_the_same_notes(self):
        r1, _r2, _r3 = self.approved_case()
        home = self.hook_env()
        topic_note = f"  {TOPIC}: 2 of the lines above"
        # SessionStart.
        claude = self.iso.run([sys.executable, str(ROOT / "tools/memory/mem.py"), "inject", "--hook"],
                              input=json.dumps({"session_id": "c-start", "source": "startup"}), cwd=self.proj)
        starts = {"claude": json.loads(claude.stdout)["hookSpecificOutput"]["additionalContext"]}
        for runtime in ("codex", "opencode"):
            out = self.iso.run(["bash", str(ROOT / "adapters" / runtime / "bin" / "preflight.sh"), "memory",
                                str(self.proj)], cwd=self.proj, extra=home)
            self.assertEqual(out.returncode, 0, out.stderr)
            starts[runtime] = out.stdout.rstrip("\n")
        self.assertEqual(starts["codex"], starts["claude"])
        self.assertEqual(starts["opencode"], starts["claude"])
        self.assertIn(topic_note, starts["claude"])
        # Prompt candidates.
        hook = ROOT / "hooks" / "mem-recall-inject.sh"
        prompt = "매출표 환불 표시"
        notes = ["  confirmed: replaces 1 earlier decision", f"  inferred topic (not evidence): {TOPIC}"]
        claude = self.iso.run(["bash", str(hook)], cwd=self.proj, extra=home, input=json.dumps(
            {"hook_event_name": "UserPromptSubmit", "prompt": prompt, "cwd": str(self.proj), "session_id": "c-1"}))
        contexts = {"claude": json.loads(claude.stdout)["hookSpecificOutput"]["additionalContext"]}
        for runtime in ("codex", "opencode"):
            out = self.iso.run(["bash", str(hook), "--prompt", prompt, "--cwd", str(self.proj), "--session-id",
                                f"{runtime}-1", "--runtime", runtime, "--format", "hook-json"], cwd=self.proj,
                               extra={**home, "MEM_CANDIDATE_DEFER_COMMIT": "1"})
            doc = json.loads(out.stdout)
            contexts[runtime] = doc["hookSpecificOutput"]["additionalContext"]
            self.assertEqual(doc["deferredCandidateReceipt"]["receipt"]["result_ids"], [r1])
            text = self.iso.run(["bash", str(ROOT / "adapters" / runtime / "bin" / "preflight.sh"), "candidates",
                                 prompt, str(self.proj), f"{runtime}-text"], cwd=self.proj, extra=home)
            self.assertEqual(text.stdout.rstrip("\n"), contexts[runtime])
        for runtime, context in contexts.items():
            with self.subTest(runtime=runtime):
                self.assertEqual(context, contexts["claude"])
                line, block = context.split("\n\n", 1)    # the typed input's recording line stands alone
                self.assertTrue(line.startswith("If this message sets or corrects how to work "), line)
                self.assertEqual(block.splitlines()[2:4], notes)


class CostGuardTest(ReadingCase):
    """The notes read by id: their statement count does not grow with the store."""

    def statements(self, ids, project):
        import mem  # noqa: E402 - imported under this test's isolated environment
        con = sqlite3.connect((self.iso.mem_store / "memory.db").as_uri() + "?mode=ro", uri=True)
        count = []
        con.set_trace_callback(count.append)
        try:
            with mock.patch.object(structure, "fence_ids", side_effect=AssertionError("project scan")), \
                    mock.patch.object(structure, "history_visible_ids", side_effect=AssertionError("project scan")):
                found = structure.notes(mem, con, project, ids)
                n_notes = len(count)
                with mock.patch.object(structure, "short_titles", wraps=structure.short_titles) as short:
                    rel = structure.related(mem, con, project, ids, exclude=ids)
                self.assertEqual([len(call.args[1]) for call in short.call_args_list], [3])   # the rows' alone
        finally:
            con.close()
        return n_notes, len(count) - n_notes, found, rel

    def test_reading_notes_cost_does_not_grow_with_the_store(self):
        added = []
        for part in range(3):   # a tidy batch adds at most ten records
            actions = [{"kind": "add", "type": "decision", "tier": "durable",
                        "body": f"Cost guard record {n} about the ledger layout.", "topics": [f"ledger-{n % 3}"]}
                       for n in range(part * 10, part * 10 + 10)]
            doc, _batch = self.apply(actions, self.input_doc())
            added += doc["added"]
        self.assertEqual(len(added), 30)
        ids = added[:3]
        project = self.pkey()
        with self.iso.patched_environ():
            small = self.statements(ids, project)
            cols = [row[1] for row in self.sql("PRAGMA table_info(records)")]
            for n in range(270):
                picked = ", ".join("?" if c == "id" else ("'[]'" if c == "topics" else c) for c in cols)
                self.sql(f"INSERT INTO records({', '.join(cols)}) SELECT {picked} FROM records WHERE id=?",
                         (f"decision_cost-filler-{n}_{n:06x}", ids[0]))
            self.assertEqual(self.sql("SELECT COUNT(*) FROM records")[0][0], 300)
            large = self.statements(ids, project)
        self.assertEqual(small[:2], large[:2])
        self.assertEqual(small[2], large[2])
        self.assertEqual(small[3], large[3])
        seeds = 3
        notes_bound = 8 + seeds * 4
        related_bound = 12 + seeds * 4 + structure.RELATED_TOPICS * 2
        self.assertLessEqual(small[0], notes_bound, small[:2])
        self.assertLessEqual(small[1], related_bound, small[:2])
        self.assertEqual(len(small[3]["rows"]), 3, small[3])


if __name__ == "__main__":
    unittest.main()
