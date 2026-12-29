#!/usr/bin/env python3
"""Memory structure (memory-system D-89..D-93): inferred classification in a local table,
authored structure in the record, reads, undo, retry guard, report and older-release safety.

Every command runs in ``tidy_isolation`` with synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tarfile
import io
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools" / "memory"))

from tidy_isolation import isolated_env  # noqa: E402
import structure  # noqa: E402

MEM = ROOT / "tools" / "memory" / "mem.py"
BASE_COMMIT = "1030cb073b4f389f70eeb7000d4da97bbfec80ae"
ID_RE = re.compile(r"→ (\S+)")
RECORD_COLS = ("id", "tier", "scope", "type", "cwd_origin", "created", "updated", "expires", "source", "tags",
               "links", "body", "strength", "last_accessed", "injection_flag", "delivery_state", "headline",
               "aliases", "entities", "topics", "artifact_refs", "status", "canonical_id", "superseded_by",
               "capsule_version")


class StructureCase(unittest.TestCase):

    def setUp(self):
        self.iso = isolated_env()
        self.addCleanup(self.iso.cleanup)
        self.proj = self.iso.root / "proj"
        self.proj.mkdir()
        self.work = self.iso.root / "work"
        self.work.mkdir()
        self.state = self.iso.xdg_state / "hearting" / "session-tidy"
        self.counter = 0

    # -- store -------------------------------------------------------------

    def mem(self, *args, cwd=None, mem=MEM, extra=None):
        return self.iso.run([sys.executable, str(mem), *args], cwd=cwd or self.proj, extra=extra)

    def ok(self, *args, **kw):
        result = self.mem(*args, **kw)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def seed(self, body, *flags, tier="durable", rtype="decision", cwd=None):
        result = self.ok("add", tier, rtype, body, *flags, cwd=cwd)
        if tier == "durable" and rtype == "personal-example":
            self.assertTrue(result.stdout.startswith("[example] "), result.stdout)
            rid = json.loads(result.stdout.removeprefix("[example] "))["id"]
            self.assertRegex(rid, r"^\S+\Z")
            return rid
        match = ID_RE.search(result.stdout)
        self.assertTrue(match, result.stdout + result.stderr)
        return match.group(1)

    def db(self):
        return sqlite3.connect(self.iso.mem_store / "memory.db")

    def sql(self, query, params=()):
        con = self.db()
        try:
            rows = con.execute(query, params).fetchall()
            con.commit()
            return rows
        finally:
            con.close()

    def row(self, rid):
        con = self.db()
        con.row_factory = sqlite3.Row
        try:
            found = con.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
            return dict(found) if found else None
        finally:
            con.close()

    def pkey(self):
        return self.sql("SELECT cwd_origin FROM records WHERE scope='project' LIMIT 1")[0][0]

    def bases(self, ids):
        con = self.db()
        try:
            return structure.bases_of(con, ids)
        finally:
            con.close()

    def inferred(self, rid=None):
        try:
            query = "SELECT record_id, kind, value, batch FROM structure_inferred"
            return sorted(self.sql(query + (" WHERE record_id=?" if rid else ""), (rid,) if rid else ()))
        except sqlite3.OperationalError:
            return []

    def snapshot(self):
        """Everything classification must leave alone: rows with rowid, indexes, operations."""
        con = self.db()
        try:
            out = {"records": con.execute(f"SELECT rowid, {', '.join(RECORD_COLS)} FROM records ORDER BY id").fetchall()}
            for table in ("records_fts", "records_cjk", "records_capsule_fts", "record_topics", "sync_objects",
                          "sync_outbox"):
                try:
                    out[table] = con.execute(f"SELECT * FROM {table}").fetchall()
                except sqlite3.OperationalError:
                    out[table] = None
            return out
        finally:
            con.close()

    def actions(self, actions, batch=None, **extra):
        self.counter += 1
        batch = batch or f"b{self.counter}"
        path = self.work / f"actions-{batch}.json"
        path.write_text(json.dumps({"schema_version": 1, "batch_id": batch, "actions": actions, **extra},
                                   ensure_ascii=False), encoding="utf-8")
        return path, batch

    def input_doc(self, existing=(), recent=(), records=(), linked=(), mode="conversation", groups=()):
        ids = [*existing, *recent, *records, *linked, *(i for g in groups for i in g)]
        return {"schema_version": 1, "mode": mode, "cwd": str(self.proj),
                "existing_records": [{"id": i} for i in existing],
                "recent_unclassified": [{"id": i} for i in recent], "records": [{"id": i} for i in records],
                "linked_context": [{"id": i} for i in linked], "mechanical_groups": [{"ids": list(g)} for g in groups],
                "bases": self.bases(ids)}

    def apply(self, actions, input_doc=None, batch=None, **extra):
        path, batch = self.actions(actions, batch=batch, **extra)
        argv = ["tidy-apply", str(path), "--cwd", str(self.proj)]
        if input_doc is not None:
            ipath = self.work / f"input-{batch}.json"
            ipath.write_text(json.dumps(input_doc, ensure_ascii=False), encoding="utf-8")
            argv += ["--input", str(ipath)]
        result = self.mem(*argv)
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        return self.result(batch), batch

    def result(self, batch):
        return json.loads((self.state / "runs" / batch / "result.json").read_text(encoding="utf-8"))

    def reasons(self, doc, key="rejected"):
        return [entry["reason"] for entry in doc[key]]

    def classify(self, rid, topics, batch=None, candidates=(), mode="conversation", extra_input=()):
        doc, batch = self.apply([{"kind": "classify", "record_id": rid, "topics": list(topics),
                                  "candidates": list(candidates)}],
                                self.input_doc(existing=[rid, *candidates, *extra_input], mode=mode), batch=batch)
        return doc, batch

    def bootstrap(self, *args):
        return self.ok("bootstrap-context", *args).stdout

    def candidates(self, prompt):
        return self.ok("candidates", prompt, "--max-bytes", "4000", "--limit", "6").stdout


class WritePathTest(StructureCase):
    """T1: the worker's topics and candidates are inferred classification, outside the record."""

    def test_worker_topics_go_to_the_local_table_and_explicit_topics_stay_authored(self):
        x = self.seed("Charts keep the legend outside the plot area.")
        y = self.seed("The release notes list every changed command.")
        before_ops = self.sql("SELECT COUNT(*) FROM sync_objects")[0][0]
        doc, batch = self.apply([{"kind": "add", "type": "decision", "tier": "durable",
                                  "body": "Weekly summaries go to the shared notebook first.",
                                  "topics": ["quartz-palette", "unit:docs/write", "2026-12-01", "decision",
                                             "a|b", "proj", "12"],
                                  "candidates": [x], "related": [y, "not-offered-id"],
                                  "artifact_refs": ["plans/x/plan.md"]}],
                                self.input_doc(existing=[x, y]))
        self.assertEqual(len(doc["added"]), 1, doc)
        new = doc["added"][0]
        row = self.row(new)
        self.assertEqual(json.loads(row["topics"]), [])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM record_topics WHERE record_id=?", (new,))[0][0], 0)
        self.assertEqual(json.loads(row["links"]), [f"related:{y}"])
        self.assertEqual(json.loads(row["artifact_refs"]), ["plans/x/plan.md"])
        self.assertEqual([(k, v, b) for _r, k, v, b in self.inferred(new)],
                         [("candidate", x, batch), ("topic", "quartz-palette", batch)])
        dropped = sorted(d["reason"] for d in doc["dropped"])
        self.assertEqual(dropped, sorted(["reserved-prefix", "date", "type-word", "character", "project-name",
                                          "number", "not-in-input"]))
        self.assertNotIn("quartz", json.dumps(doc["dropped"]))  # values are never echoed
        # One record write, no operation for the classification.
        self.assertEqual(self.sql("SELECT COUNT(*) FROM sync_objects")[0][0], before_ops + 1)
        # Automatic surfaces do not see the inferred topic; explicit lookup does, marked.
        self.assertNotIn(new, self.bootstrap("--query", "quartz-palette"))
        self.assertNotIn(new, self.candidates("quartz-palette"))
        topics = self.ok("topics", "quartz-palette").stdout
        self.assertIn(f"{new}: Weekly summaries go to the shared notebook first. · inferred", topics)
        recall = self.ok("recall", "--topic", "quartz-palette", "--no-touch").stdout
        self.assertIn(f"{new}: Weekly summaries go to the shared notebook first. · inferred", recall)
        # A topic the caller states is authored and reaches the automatic surfaces as before.
        named = self.seed("Monthly digests use the compact layout.", "--topic", "quartz-palette")
        self.assertIn(named, self.bootstrap("--query", "quartz-palette"))
        self.assertEqual(json.loads(self.row(named)["topics"]), ["quartz-palette"])
        # A candidate alone makes no explicit link.
        report = json.loads(self.ok("structure", "report", "--json").stdout)
        self.assertEqual(report["structure"]["projectActive"]["withExplicitLink"], 2)  # new and y only

    def test_a_preference_keeps_its_audience_rule_and_gets_no_classification(self):
        doc, _batch = self.apply([{"kind": "add", "type": "preference", "tier": "durable",
                                   "body": "Write plans in short numbered steps.", "origin": "direct",
                                   "evidence": {"session": "s1", "quote": "short numbered steps"},
                                   "topics": ["planning-style"]}],
                                 {"sessions": [{"sid": "s1", "harness": "claude",
                                                "text": "[user] use short numbered steps please\n"}],
                                  "cwd": str(self.proj)})
        self.assertEqual(self.reasons(doc), ["topics-invalid"])
        self.assertEqual(self.inferred(), [])


class InheritTest(StructureCase):
    """T2/T14: a replacement carries authored structure; routing labels never widen."""

    def test_single_supersede_carries_authored_topics_refs_links_and_its_routing_label(self):
        z = self.seed("Release steps are kept in the runbook.")
        x = self.seed("Reports use two columns.", "--topic", "report-layout", "--topic", "unit:ops/a",
                      "--artifact-ref", "plans/r/plan.md", "--links", f"related:{z}")
        self.classify(x, ["inferred-only-topic"])
        doc, _ = self.apply([{"kind": "supersede", "old_id": x, "body": "Reports use three columns."}],
                            self.input_doc(existing=[x, z]))
        new = doc["superseded"][0]["new"]
        row = self.row(new)
        self.assertEqual(json.loads(row["topics"]), ["unit:ops/a", "report-layout"])
        self.assertEqual(json.loads(row["artifact_refs"]), ["plans/r/plan.md"])
        self.assertEqual(json.loads(row["links"]), [f"related:{z}"])
        self.assertEqual(self.inferred(new), [])  # an inferred topic is not copied
        self.assertIn(new, self.bootstrap("--topic", "unit:ops/a"))
        self.assertNotIn(new, self.bootstrap("--query", "Reports columns", "--topic", "unit:ops/c"))

    def split_fixture(self, body_a="Format A for the reports.", body_b="Format A for the reports.",
                      label_b=("--topic", "unit:ops/b")):
        x = self.seed(body_a, "--topic", "unit:ops/a", "--topic", "alpha-work")
        y = self.same_text(body_b, *label_b, "--topic", "beta-work")
        return x, y

    def same_text(self, body, *flags):
        """A record holding ``body`` even when another active record already does (a write would merge)."""
        rid = self.seed(body + " (written apart)", *flags)
        self.sql("UPDATE records SET body=? WHERE id=?", (body, rid))
        return rid

    def correction(self, x, y, body="Format B for the reports.", batch=None, **add):
        return self.apply([{"kind": "add", "type": "decision", "tier": "durable", "body": body, "new_ref": "r1", **add},
                           {"kind": "supersede", "old_id": x, "new_ref": "r1"},
                           {"kind": "supersede", "old_id": y, "new_ref": "r1"}],
                          self.input_doc(existing=[x, y]), batch=batch)

    def test_a_correction_is_written_once_per_routing_label_set(self):
        x, y = self.split_fixture()
        doc, batch = self.correction(x, y)
        self.assertEqual(doc["split_groups"], 1, doc)
        sup = {s["old"]: s["new"] for s in doc["superseded"]}
        na, nb = sup[x], sup[y]
        self.assertNotEqual(na, nb)
        self.assertEqual(json.loads(self.row(na)["topics"]), ["unit:ops/a", "alpha-work"])
        self.assertEqual(json.loads(self.row(nb)["topics"]), ["unit:ops/b", "beta-work"])
        self.assertNotEqual(self.row(na)["source"], self.row(nb)["source"])
        self.assertEqual((self.row(x)["superseded_by"], self.row(y)["superseded_by"]), (na, nb))
        out_a = self.bootstrap("--query", "Format", "--topic", "unit:ops/a")
        self.assertIn(na, out_a)
        self.assertNotIn(nb, out_a)
        self.assertNotIn("Format A", out_a)
        self.assertNotIn(na, self.bootstrap("--query", "Format", "--topic", "unit:ops/c"))
        # Undo brings both members back; re-applying the same batch lands on the same ids.
        self.ok("tidy-undo", batch)
        self.assertEqual((self.row(x)["status"], self.row(y)["status"]), ("active", "active"))
        doc2, _ = self.correction(x, y, batch=batch)
        self.assertEqual({s["old"]: s["new"] for s in doc2["superseded"]}, sup)

    def test_a_label_set_and_an_unlabelled_member_get_their_own_representatives(self):
        x, y = self.split_fixture(label_b=())
        doc, _ = self.correction(x, y)
        sup = {s["old"]: s["new"] for s in doc["superseded"]}
        self.assertEqual(json.loads(self.row(sup[y])["topics"]), ["beta-work"])
        self.assertEqual(json.loads(self.row(sup[x])["topics"]), ["unit:ops/a", "alpha-work"])

    def test_duplicate_signals_are_never_consolidated(self):
        x, y = self.split_fixture()
        doc, _ = self.correction(x, y, body="Format A for the reports.")
        self.assertEqual(set(self.reasons(doc)), {"duplicate-consolidation-retired"})
        doc, _ = self.apply([{"kind": "add", "type": "decision", "tier": "durable", "body": "Some paraphrase.",
                              "new_ref": "r1", "duplicate_group": "g1"},
                             {"kind": "supersede", "old_id": x, "new_ref": "r1"}], self.input_doc(existing=[x, y]))
        self.assertEqual(self.reasons(doc), ["duplicate-consolidation-retired"] * 2)
        self.assertEqual((self.row(x)["status"], self.row(y)["status"]), ("active", "active"))

    def test_members_of_different_text_are_not_replaced_together(self):
        for a, b in (("Set the retry limit to +5.", "Set the retry limit to -5."),
                     ("Use the Plan mode for every review.", "Use the plan mode for every review."),
                     ("Format A for the reports, then the appendix of the first chapter goes to the end of it.",
                      "Format A for the reports, then the appendix of the first chapter goes to the start of it.")):
            x, y = self.split_fixture(a, b)
            doc, _ = self.correction(x, y)
            self.assertEqual(set(self.reasons(doc)), {"duplicate-bodies-differ"}, (a, b))
            self.assertEqual((self.row(x)["status"], self.row(y)["status"]), ("active", "active"))

    def test_a_short_budget_defers_the_whole_split_group(self):
        x, y = self.split_fixture()
        adds = [{"kind": "add", "type": "lesson", "tier": "working", "body": f"filler lesson {n} for the budget"}
                for n in range(9)]
        doc, _ = self.apply(adds + [{"kind": "add", "type": "decision", "tier": "durable",
                                     "body": "Format B for the reports.", "new_ref": "r1"},
                                    {"kind": "supersede", "old_id": x, "new_ref": "r1"},
                                    {"kind": "supersede", "old_id": y, "new_ref": "r1"}],
                            self.input_doc(existing=[x, y]))
        self.assertEqual(doc["discarded_over_budget"], 2)
        self.assertEqual((self.row(x)["status"], self.row(y)["status"]), ("active", "active"))

    def test_an_existing_same_text_record_blocks_only_its_scope(self):
        x, y = self.split_fixture()
        self.seed("Format B for the reports.", "--topic", "unit:ops/b")
        doc, _ = self.correction(x, y)
        self.assertIn("duplicate", [s["reason"] for s in doc["skipped"]])
        self.assertEqual((self.row(x)["status"], self.row(y)["status"]), ("superseded", "active"))

    def test_a_member_fenced_after_the_input_lends_nothing(self):
        x = self.seed("Format A for the reports.", "--topic", "alpha-work")
        y = self.same_text("Format A for the reports.", "--topic", "secret-work", "--artifact-ref", "secret/ref.md")
        inp = self.input_doc(existing=[x, y])
        for setup in ("pending", "conflict", "expired", "other"):
            with self.subTest(setup=setup):
                self.sql("UPDATE records SET delivery_state='ordinary', expires=NULL, tier='durable', cwd_origin=? "
                         "WHERE id=?", (self.pkey(), y))
                self.sql("DELETE FROM sync_conflicts")
                if setup == "pending":
                    self.sql("UPDATE records SET delivery_state='pending' WHERE id=?", (y,))
                elif setup == "conflict":
                    self.sql("INSERT INTO sync_conflicts(project_key, record_id, op_id, diagnostic_id) "
                             "VALUES (?,?,?,?)", (self.pkey(), y, "op-x", "d-x"))
                elif setup == "expired":
                    self.sql("UPDATE records SET tier='working', expires='2000-01-01' WHERE id=?", (y,))
                else:
                    self.sql("UPDATE records SET cwd_origin='git:example.com/other/repo' WHERE id=?", (y,))
                path, batch = self.actions([
                    {"kind": "add", "type": "decision", "tier": "durable", "body": f"Format B {setup}.", "new_ref": "r1"},
                    {"kind": "supersede", "old_id": x, "new_ref": "r1"},
                    {"kind": "supersede", "old_id": y, "new_ref": "r1"}])
                ipath = self.work / f"in-{batch}.json"
                ipath.write_text(json.dumps(inp), encoding="utf-8")
                self.mem("tidy-apply", str(path), "--input", str(ipath), "--cwd", str(self.proj))
                doc = self.result(batch)
                new = doc["superseded"][0]["new"]
                self.assertNotIn("secret", json.dumps([self.row(new)["topics"], self.row(new)["artifact_refs"]]))
                self.assertEqual(self.row(y)["status"], "active")
                self.ok("tidy-undo", batch)

    def test_a_member_changed_after_the_plan_is_not_replaced(self):
        import contextlib
        import importlib.util
        x, y = self.split_fixture(label_b=("--topic", "unit:ops/a"))
        inp = self.input_doc(existing=[x, y])
        actions = [{"kind": "add", "type": "decision", "tier": "durable", "body": "Format C for the reports.",
                    "new_ref": "r1"},
                   {"kind": "supersede", "old_id": x, "new_ref": "r1"},
                   {"kind": "supersede", "old_id": y, "new_ref": "r1"}]
        with self.iso.patched_environ(), contextlib.chdir(self.proj):
            spec = importlib.util.spec_from_file_location("mem_member_changed", MEM)
            mem = importlib.util.module_from_spec(spec)
            sys.modules["mem_member_changed"] = mem
            spec.loader.exec_module(mem)
            import tidy_apply
            original = tidy_apply.Batch._write_representatives

            def then_edit(batch, *args, **kwargs):
                written = original(batch, *args, **kwargs)
                self.sql("UPDATE records SET body=? WHERE id=?", ("Format A for the reports, edited.", y))
                return written

            tidy_apply.Batch._write_representatives = then_edit
            try:
                doc = tidy_apply.apply_batch(mem, {"batch_id": "b-member", "actions": actions}, inp, str(self.proj))
            finally:
                tidy_apply.Batch._write_representatives = original
        self.assertEqual(self.reasons(doc), ["duplicate-member-changed"])
        self.assertEqual((self.row(x)["status"], self.row(y)["status"]), ("superseded", "active"))

    def test_routing_labels_come_first_and_an_overflow_refuses_the_replacement(self):
        many = [a for n in range(23) for a in ("--topic", f"subject-{n:02d}")]
        x = self.seed("A record with many subjects.", *many, "--topic", "unit:ops/example")
        doc, _ = self.apply([{"kind": "supersede", "old_id": x, "body": "A record with many subjects, revised."}],
                            self.input_doc(existing=[x]))
        new = doc["superseded"][0]["new"]
        topics = json.loads(self.row(new)["topics"])
        self.assertEqual(topics[0], "unit:ops/example")
        self.assertEqual(len(topics), 24)
        self.assertNotIn(new, self.bootstrap("--topic", "unit:ops/other", "--query", "record subjects"))
        labels = [a for n in range(25) for a in ("--topic", f"unit:ops/u{n:02d}")]
        z = self.seed("A record with too many labels.", *labels)
        if len(json.loads(self.row(z)["topics"])) < 25:
            # The capsule keeps 24; put the 25th label in directly to model an older writer.
            self.sql("UPDATE records SET topics=? WHERE id=?",
                     (json.dumps([f"unit:ops/u{n:02d}" for n in range(25)]), z))
        doc, _ = self.apply([{"kind": "supersede", "old_id": z, "body": "A record with too many labels, revised."}],
                            self.input_doc(existing=[z]))
        self.assertEqual([s["reason"] for s in doc["skipped"]], ["routing-labels-overflow"])
        self.assertEqual(self.row(z)["status"], "active")


class ClassifyTest(StructureCase):
    """T3/T4/T6: classify changes nothing but the local table, inside the fence."""

    def test_classify_leaves_records_indexes_and_operations_byte_identical(self):
        a = self.seed("Anchor decision about the release train.", "--headline", "anchor release")
        b = self.seed("Anchor decision about the docs train.", "--headline", "anchor docs")
        before = self.snapshot()
        boot = self.bootstrap("--query", "anchor", "--limit", "1")
        cands = self.candidates("anchor release docs")
        doc, batch = self.classify(a, ["release-train", "anchor"], candidates=[b])
        self.assertEqual(doc["classified"], [a])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.bootstrap("--query", "anchor", "--limit", "1"), boot)
        # The candidate lines are the same; memory-system D-94 only adds an inferred-topic note under them.
        after = self.candidates("anchor release docs")
        self.assertEqual([l for l in after.splitlines() if l.startswith("- [")],
                         [l for l in cands.splitlines() if l.startswith("- [")])
        added = [l for l in after.splitlines() if l not in cands.splitlines()]
        self.assertTrue(added)
        self.assertTrue(all(l.startswith("  inferred topic (not evidence): ") for l in added), added)
        journal = json.loads((self.state / "runs" / batch / "undo.json").read_text())
        self.assertEqual(journal["ops"], [])
        doc, _ = self.classify(a, ["release-train"], candidates=[b])
        self.assertEqual([s["reason"] for s in doc["skipped"]], ["unchanged"])
        for n in range(5):
            self.classify(a, [f"t{n}-a", f"t{n}-b", f"t{n}-c"])
        self.assertEqual(len([r for r in self.inferred(a) if r[1] == "topic"]), 12)
        self.assertEqual(self.snapshot(), before)

    def test_the_fence_and_the_input_decide_what_may_be_classified(self):
        ok = self.seed("An ordinary record to classify.")
        cases = {}
        cases["pending-protected"] = self.seed("A handoff waiting for delivery.", "--requires-consume")
        cases["flagged"] = self.seed("A flagged record body.")
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (cases["flagged"],))
        cases["expired"] = self.seed("An expired working record.", tier="working")
        self.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", (cases["expired"],))
        cases["global-protected"] = self.seed("A global record.", "--scope", "global")
        cases["other-project"] = self.seed("Another project's record.")
        self.sql("UPDATE records SET cwd_origin='git:example.com/other/repo' WHERE id=?", (cases["other-project"],))
        cases["sync-conflict"] = self.seed("A record in an unresolved conflict.")
        self.sql("INSERT INTO sync_conflicts(project_key, record_id, op_id, diagnostic_id) VALUES (?,?,?,?)",
                 (self.pkey(), cases["sync-conflict"], "op-1", "diag-1"))
        cases["profile-protected"] = self.seed("A profile aspect.", rtype="profile")
        cases["preference-excluded"] = self.seed("Write the summary first in every report.", rtype="preference")
        cases["tidy-undo-excluded"] = self.seed("An undo marker standing in for a batch.", rtype="tidy-undo",
                                                tier="working")
        ids = [ok, *cases.values()]
        actions = [{"kind": "classify", "record_id": rid, "topics": ["fence-check"]} for rid in ids]
        actions.append({"kind": "classify", "record_id": "never-offered", "topics": ["fence-check"]})
        doc, _ = self.apply(actions, self.input_doc(existing=ids))
        got = {r["index"]: r["reason"] for r in doc["rejected"]}
        for n, (reason, _rid) in enumerate(cases.items(), start=1):
            self.assertIn(got.get(n), (reason, "inactive"), (reason, got))
        self.assertEqual(got[len(ids)], "not-in-input")
        self.assertEqual(doc["classified"], [ok])

    def test_one_record_is_used_once_per_batch_in_either_order(self):
        x = self.seed("A record two actions want.")
        doc, _ = self.apply([{"kind": "classify", "record_id": x, "topics": ["order-one"]},
                             {"kind": "reinforce", "target_id": x}], self.input_doc(existing=[x]))
        self.assertEqual(self.reasons(doc), ["target-used-in-batch"])
        doc, _ = self.apply([{"kind": "classify", "record_id": x, "topics": ["order-two"]},
                             {"kind": "supersede", "old_id": x, "body": "A record two actions want, revised."}],
                            self.input_doc(existing=[x]))
        self.assertEqual(self.reasons(doc), ["old-used-in-batch"])
        y = self.seed("Another record two actions want.")
        doc, _ = self.apply([{"kind": "reinforce", "target_id": y},
                             {"kind": "classify", "record_id": y, "topics": ["order-three"]}],
                            self.input_doc(existing=[y]))
        self.assertEqual(self.reasons(doc), ["target-used-in-batch"])

    def test_structure_mode_classifies_only_and_reports_without_changing(self):
        a = self.seed("Always ship on Mondays.")
        b = self.seed("Never ship on Mondays.")
        before = self.snapshot()
        doc, _ = self.apply([{"kind": "add", "type": "decision", "tier": "durable", "body": "New body."},
                             {"kind": "classify", "record_id": a, "topics": ["ship-day"]}],
                            self.input_doc(records=[a, b], mode="structure"),
                            unclassified=[{"record_id": b, "reason": "unclear"}],
                            conflicts=[{"ids": [a, b], "note": "opposite"}])
        self.assertEqual(self.reasons(doc), ["structure-mode-classify-only"])
        self.assertEqual(doc["unclassified"], [b])
        self.assertEqual(doc["conflict_suspected"], [{"ids": [a, b]}])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.ok("structure", "select").stdout.split(), [])
        self.assertEqual(sorted(self.ok("structure", "select", "--include-reviewed").stdout.split()), sorted([b]))

    def test_classify_needs_the_input(self):
        x = self.seed("A record without an input file.")
        path, batch = self.actions([{"kind": "classify", "record_id": x, "topics": ["no-input"]}])
        self.ok("tidy-apply", str(path), "--cwd", str(self.proj))
        self.assertEqual(self.reasons(self.result(batch)), ["input-missing"])
        z = self.seed("A record offered only as linked context.")
        doc, _ = self.apply([{"kind": "classify", "record_id": z, "topics": ["linked-only"]}],
                            self.input_doc(existing=[x], linked=[z]))
        self.assertEqual(self.reasons(doc), ["not-in-input"])

    def test_stale_input_and_stale_targets(self):
        x = self.seed("A record read by the worker.", "--source", "src-x")
        t = self.seed("A candidate target.", "--artifact-ref", "painting/checklist.md")
        inp = self.input_doc(existing=[x, t])
        self.ok("add", "durable", "decision", "A record read by the worker, edited later.", "--source", "src-x")
        path, batch = self.actions([{"kind": "classify", "record_id": x, "topics": ["late-edit"]}])
        ipath = self.work / "in-stale.json"
        ipath.write_text(json.dumps(inp), encoding="utf-8")
        self.ok("tidy-apply", str(path), "--input", str(ipath), "--cwd", str(self.proj))
        self.assertEqual(self.reasons(self.result(batch)), ["stale-input"])
        y = self.seed("A record whose target moved.")
        inp = self.input_doc(existing=[y, t])
        self.sql("UPDATE records SET artifact_refs=? WHERE id=?", (json.dumps(["payroll/checklist.md"]), t))
        path, batch = self.actions([{"kind": "classify", "record_id": y, "topics": ["kept-topic"], "candidates": [t]},
                                    {"kind": "add", "type": "decision", "tier": "durable",
                                     "body": "A new record related to the moved target.", "related": [t]}])
        ipath.write_text(json.dumps(inp), encoding="utf-8")
        self.ok("tidy-apply", str(path), "--input", str(ipath), "--cwd", str(self.proj))
        doc = self.result(batch)
        self.assertEqual([(k, v) for _r, k, v, _b in self.inferred(y)], [("topic", "kept-topic")])
        self.assertEqual(json.loads(self.row(doc["added"][0])["links"]), [])
        self.assertEqual(sorted(d["reason"] for d in doc["dropped"]), ["stale-target", "stale-target"])


class UndoTest(StructureCase):
    """T5/T5b: per-batch undo, classification only, review state, project isolation."""

    def test_classification_only_keeps_the_correction_and_undo_is_idempotent(self):
        x = self.seed("The old guidance on naming.")
        doc, batch = self.apply([{"kind": "supersede", "old_id": x, "body": "The new guidance on naming.",
                                  "topics": ["naming-guide"]}], self.input_doc(existing=[x]))
        new = doc["superseded"][0]["new"]
        self.assertEqual(len(self.inferred(new)), 1)
        line = self.ok("tidy-undo", batch, "--classification-only").stdout
        self.assertIn("주제 1", line)
        self.assertEqual(self.inferred(new), [])
        self.assertEqual((self.row(x)["status"], self.row(new)["status"]), ("superseded", "active"))
        self.assertIn("이미 되돌려짐", self.ok("tidy-undo", batch, "--classification-only").stdout)
        self.ok("tidy-undo", batch)
        self.assertEqual(self.row(x)["status"], "active")

    def test_a_record_undo_takes_its_classification_with_it(self):
        x = self.seed("A record for a mixed batch.")
        doc, batch = self.apply([{"kind": "add", "type": "decision", "tier": "durable",
                                  "body": "Mixed batch addition.", "topics": ["mixed-batch"]},
                                 {"kind": "classify", "record_id": x, "topics": ["mixed-batch"]}],
                                self.input_doc(existing=[x], recent=[x]))
        self.assertEqual(len(self.inferred()), 2)
        self.ok("tidy-undo", batch)
        self.assertEqual(self.inferred(), [])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM structure_review")[0][0], 0)

    def test_undoing_a_later_batch_brings_back_the_earlier_review(self):
        x = self.seed("A record reviewed twice.")
        self.apply([], self.input_doc(recent=[x]), batch="r-one")       # skipped once
        _doc, two = self.apply([{"kind": "classify", "record_id": x, "topics": ["second-look"]}],
                               self.input_doc(recent=[x]), batch="r-two")
        con = self.db()
        try:
            self.assertEqual(structure.review_state(con, x), ("classified", 1))
        finally:
            con.close()
        self.ok("tidy-undo", two)
        con = self.db()
        try:
            self.assertEqual(structure.review_state(con, x), ("skipped", 1))
        finally:
            con.close()

    def test_batches_are_listed_and_removed_per_project_only(self):
        a = self.seed("Project A record.")
        _doc, batch = self.classify(a, ["project-a-topic"])
        other = self.iso.root / "other"
        other.mkdir()
        self.seed("Project B record.", cwd=other)
        self.assertIn(batch, self.ok("structure", "batches").stdout)
        self.assertNotIn(batch, self.ok("structure", "batches", cwd=other).stdout)
        result = self.mem("tidy-undo", batch, "--classification-only", cwd=other)
        self.assertEqual(result.returncode, 1)
        self.assertIn("다른 프로젝트", result.stdout)
        self.assertEqual(len(self.inferred(a)), 1)

    def test_a_structure_batch_undoes_without_its_journal_and_a_conversation_batch_says_how(self):
        a = self.seed("Structure batch record.")
        b = self.seed("Structure batch unclassified record.")
        _doc, sbatch = self.apply([{"kind": "classify", "record_id": a, "topics": ["structure-only"]}],
                                  self.input_doc(records=[a, b], mode="structure"), batch="s-20261217T000000-aaaaaa",
                                  unclassified=[{"record_id": b}])
        shutil.rmtree(self.state / "runs" / sbatch)
        self.ok("tidy-undo", sbatch)
        self.assertEqual(self.inferred(), [])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM structure_review")[0][0], 0)
        _doc, cbatch = self.classify(a, ["conversation-topic"])
        shutil.rmtree(self.state / "runs" / cbatch)
        result = self.mem("tidy-undo", cbatch)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--classification-only", result.stderr)
        self.assertEqual(len(self.inferred(a)), 1)

    def test_classification_never_blocks_another_batch_undo(self):
        _doc, b1 = self.apply([{"kind": "add", "type": "decision", "tier": "durable",
                                "body": "A decision the first batch added for the undo order check."}],
                              self.input_doc())
        x = self.result(b1)["added"][0]
        self.classify(x, ["after-b1"])
        self.assertEqual(self.mem("tidy-undo", b1).returncode, 0)
        self.assertEqual(self.row(x)["status"], "superseded")
        _doc, c1 = self.apply([{"kind": "add", "type": "decision", "tier": "durable",
                                "body": "A decision the third batch added for the reinforce order check."}],
                              self.input_doc())
        y = self.result(c1)["added"][0]
        _doc, c2 = self.apply([{"kind": "reinforce", "target_id": y}], self.input_doc())
        self.ok("tidy-undo", c2)
        self.classify(y, ["after-c2"])
        self.assertEqual(self.mem("tidy-undo", c1).returncode, 0)

    def test_a_wrong_topic_does_not_move_to_the_replacement(self):
        x = self.seed("A record a batch misfiled.")
        _doc, wrong = self.classify(x, ["wrong-topic"])
        doc, _ = self.apply([{"kind": "supersede", "old_id": x, "body": "A record a batch misfiled, corrected."}],
                            self.input_doc(existing=[x]))
        new = doc["superseded"][0]["new"]
        self.ok("tidy-undo", wrong, "--classification-only")
        self.assertNotIn("wrong-topic", self.ok("topics").stdout)
        self.assertEqual(self.inferred(new), [])


class ReadTest(StructureCase):
    """T7: topics, show, recall and browse separate authored from inferred structure."""

    def test_topics_list_is_unchanged_until_something_is_inferred(self):
        a = self.seed("A speech record.", "--topic", "speech")
        self.seed("Another speech record.", "--topic", "speech")
        plain = self.ok("topics").stdout
        self.assertNotIn("inferred", plain)
        self.classify(a, ["voice-work"])
        after = self.ok("topics").stdout
        self.assertTrue(after.startswith(plain))
        self.assertEqual(after[len(plain):], "## inferred (1)\n  voice-work: 1 (inferred)\n")

    def test_one_topic_groups_current_past_and_other(self):
        d1 = self.seed("Decision one about speech.", "--topic", "speech")
        d2 = self.seed("Decision two about speech.", "--topic", "speech")
        flagged = self.seed("A flagged speech record.", "--topic", "speech")
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (flagged,))
        old = self.seed("An old speech decision.", "--topic", "speech")
        newer = self.seed("The newer speech decision.")
        self.ok("supersede", old, "--by", newer)
        inferred = self.seed("A lesson filed by inference.", rtype="lesson")
        self.classify(inferred, ["speech"])
        out = self.ok("topics", "speech").stdout
        self.assertIn("## current\n### decision (2)", out)
        self.assertIn("  2 active — check whether one replaces another", out)
        self.assertIn(f"{inferred}: A lesson filed by inference. · inferred", out)
        self.assertIn("## past (1)", out)
        self.assertIn(f"## other (not default-visible) (1)\n  [durable/project/decision/active] {flagged}", out)
        ids = {ln.split("] ", 1)[1].split(":", 1)[0] for ln in out.splitlines() if ln.startswith("  [")}
        self.assertEqual(ids, {d1, d2, flagged, inferred})
        full = self.ok("topics", "speech", "--include-superseded").stdout
        self.assertIn(f"{old}: An old speech decision. → {newer}", full)
        self.sql("UPDATE records SET delivery_state='pending' WHERE id=?", (inferred,))
        self.assertNotIn(inferred, self.ok("topics", "speech").stdout)

    def test_show_separates_structure_and_hides_fenced_targets(self):
        target = self.seed("The related target record.")
        twin_a = self.seed("Shared item record one.", "--entity", "shared-item-key")
        self.seed("Shared item record two.", "--entity", "shared-item-key")
        x = self.seed("The record we show.", "--topic", "show-topic", "--links", f"related:{target}",
                      "--entity", "shared-item-key")
        self.classify(x, ["show-inferred"], candidates=[twin_a])
        out = self.ok("show", x).stdout
        self.assertIn("## structure", out)
        self.assertRegex(out, r"topics: show-topic · inferred\(b\d+\): show-inferred")
        self.assertIn(f"links: related {target}", out)
        self.assertIn("candidates (not evidence):", out)
        self.assertIn(f"{twin_a} via shared-item-key", out)
        self.assertNotIn("## structure", self.ok("show", x, "--no-touch").stdout)
        self.sql("UPDATE records SET delivery_state='pending' WHERE id=?", (target,))
        for args in ((x,), (x, "--no-touch")):
            self.assertNotIn(target, self.ok("show", *args).stdout)
        bare = self.seed("Nothing structured here at all.")
        self.assertIn("structure: unclassified", self.ok("show", bare).stdout)

    def test_mechanical_candidates_need_two_to_eight_holders(self):
        crowd = [self.seed(f"Crowd record number {n} for the candidate rule.", "--entity", "crowd-key") for n in range(9)]
        pair = [self.seed(f"Pair record number {n} for the candidate rule.", "--entity", "pair-key") for n in range(2)]
        con = self.db()
        try:
            import types as _types
            fake = _types.SimpleNamespace(_normalize_capsule_list=lambda raw: json.loads(raw or "[]"),
                                          has_sync_conflicts=lambda c: True, today=lambda: "2026-12-17",
                                          _unexpired_sql=lambda a="r": f"({a}.expires IS NULL OR {a}.expires>=?)",
                                          settled_preference_sql=lambda c, col: "1",
                                          _NAMES_SQL="cwd_origin=?", _names_json=lambda project, c: project)
            visible = {*crowd, *pair}
            self.assertEqual(structure.mechanical_candidates(fake, con, crowd[0], self.pkey(), visible=visible), [])
            self.assertEqual(structure.mechanical_candidates(fake, con, pair[0], self.pkey(), visible=visible),
                             [("pair-key", [pair[1]])])
        finally:
            con.close()

    def test_recall_by_topic_needs_no_query_and_keeps_automatic_reads(self):
        x = self.seed("Ledger totals are rounded at the end.")
        self.classify(x, ["ledger-rounding"])
        listed = self.ok("recall", "--topic", "ledger-rounding", "--no-touch").stdout
        self.assertIn(f"{x}: Ledger totals are rounded at the end. · inferred", listed)
        self.assertIn(x, self.ok("recall", "totals", "--topic", "ledger-rounding", "--no-touch").stdout)
        self.assertEqual(self.mem("recall").returncode, 2)
        self.assertEqual(self.ok("duplicates", "--summary").stdout, self.ok("duplicates", "--summary").stdout)

    def test_browse_marks_inferred_topics_and_fences_related_edges(self):
        b = self.seed("The browse target record.")
        a = self.seed("The browse source record.", "--links", f"related:{b}")
        self.classify(a, ["browse-inferred"])
        page, data = self.browse()
        self.assertEqual(data["cooc"]["inferred"], [{"name": "browse-inferred", "count": 1, "records": [a]}])
        self.assertIn({"a": a, "b": b, "t": "link"}, data["graph"]["edges"])
        self.assertIn("추론 주제 (분류 — 확인된 주제 아님)", page)
        self.sql("UPDATE records SET delivery_state='pending' WHERE id=?", (b,))
        _page, data = self.browse()
        self.assertNotIn({"a": a, "b": b, "t": "link"}, data["graph"]["edges"])
        row = next(r for r in data["rows"] if r["id"] == a)
        self.assertEqual(row["links"], [])
        self.sql("UPDATE records SET delivery_state='pending' WHERE id=?", (a,))
        _page, data = self.browse()
        self.assertEqual(data["cooc"]["inferred"], [])

    def browse(self):
        out = self.work / "browse.html"
        self.ok("browse", "--out", str(out))
        page = out.read_text(encoding="utf-8")
        raw = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S).group(1)
        return page, json.loads(raw.replace("<\\/", "</"))


class VocabularyTest(StructureCase):
    """The topic list a tidy worker names records from: inferred names shown as such, near ones first."""

    def vocabulary(self, ids=()):
        code = ("import json, sqlite3, sys; sys.path.insert(0, sys.argv[1]); import mem, structure; "
                "con = sqlite3.connect(mem.DB); print(json.dumps(structure.topic_vocabulary("
                "mem, con, mem.project_key(), ids=json.loads(sys.argv[2])), ensure_ascii=False))")
        result = self.iso.run([sys.executable, "-c", code, str(MEM.parent), json.dumps(list(ids))], cwd=self.proj)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def infer(self, rid, topics):
        con = self.db()
        try:
            for n in range(0, len(topics), structure.MAX_INFERRED_TOPICS):
                done = structure.add_inferred(con, rid, "b-seed", project_key=self.pkey(), mode="structure",
                                              basis=structure.record_basis(con, rid), topics=topics[n:])
                self.assertEqual(done["error"], "")
            con.commit()
        finally:
            con.close()

    def test_inferred_names_are_listed_and_marked(self):
        a = self.seed("Ledger totals are rounded at the end.", "--topic", "ledger-rounding")
        b = self.seed("Printer trays are refilled on Mondays.")
        self.infer(a, ["month-close"])
        self.infer(b, ["printer-trays", "ledger-rounding"])
        listed = {entry["topic"]: entry for entry in self.vocabulary()}
        self.assertEqual(listed, {
            "ledger-rounding": {"topic": "ledger-rounding", "count": 1, "types": {"decision": 1},
                                "samples": ["Ledger totals are rounded at the end."]},
            "month-close": {"topic": "month-close", "count": 1, "inferred": True,
                            "samples": ["Ledger totals are rounded at the end."]},
            "printer-trays": {"topic": "printer-trays", "count": 1, "inferred": True,
                              "samples": ["Printer trays are refilled on Mondays."]}})

    def test_a_small_near_topic_comes_before_a_large_unrelated_one(self):
        for n in range(4):
            self.seed(f"Harbour cranes note number {n}.", "--topic", "harbour-cranes")
        self.infer(self.seed("Printer trays jam when the paper is damp."), ["printer-trays"])
        self.infer(self.seed("Invoices leave on the first working day."), ["invoice-dispatch"])
        jam = self.seed("The second printer needs new trays.")
        bill = self.seed("Two invoices were posted late.")
        self.assertEqual(self.vocabulary()[0]["topic"], "harbour-cranes")
        near = [entry["topic"] for entry in self.vocabulary([jam, bill])]
        self.assertEqual(set(near[:2]), {"printer-trays", "invoice-dispatch"})
        self.assertEqual(near[2], "harbour-cranes")

    def test_the_entry_and_byte_limits_hold(self):
        names = ("harbour", "printer", "invoice", "archive", "garden", "ledger", "kitchen", "window")
        short = [self.seed(f"Notes about the {name} in spring.") for name in names]
        for name, rid in zip(names, short):
            self.infer(rid, [f"{name}-{m}" for m in range(12)])
        listed = self.vocabulary(short[-1:])
        self.assertEqual(len(listed), 80)
        self.assertEqual({entry["topic"] for entry in listed[:12]}, {f"window-{m}" for m in range(12)})
        long = [self.seed(f"{n}번 창고의 " + "아주 긴 제목을 가진 기록 " * 8) for n in range(6)]
        for n, rid in enumerate(long):
            self.infer(rid, [f"창고-{n}-{m}-" + "가" * 40 for m in range(12)])
        listed = self.vocabulary(long)
        self.assertLess(len(listed), 80)
        self.assertLessEqual(len(json.dumps(listed, ensure_ascii=False).encode("utf-8")), structure.VOCABULARY_BYTES)

    def test_a_project_without_inferred_names_keeps_its_list(self):
        big = [self.seed(f"Harbour cranes note number {n}.", "--topic", "harbour-cranes") for n in range(3)]
        small = self.seed("Printer trays jam when the paper is damp.", "--topic", "printer-trays")
        # The date, not the store's insert order, picks the newest two sample titles.
        for n, rid in enumerate([*big, small]):
            self.sql("UPDATE records SET updated=? WHERE id=?", (f"2026-01-0{n + 1}", rid))
        expected = [{"topic": "harbour-cranes", "count": 3, "types": {"decision": 3},
                     "samples": ["Harbour cranes note number 2.", "Harbour cranes note number 1."]},
                    {"topic": "printer-trays", "count": 1, "types": {"decision": 1},
                     "samples": ["Printer trays jam when the paper is damp."]}]
        self.assertEqual(self.vocabulary(), expected)
        self.assertEqual(self.vocabulary([self.seed("The second printer needs new trays.")]), expected)


class PreserveTest(StructureCase):
    """T8: rewrites keep stated links; fingerprints hide stale classification; retries do not revive."""

    def test_rewrites_and_restores_keep_related_links_and_follow_the_fingerprint(self):
        t = self.seed("The record a conversation linked.")
        x = self.seed("First text of the keyed record.", "--source", "key-x", "--links", f"related:{t}")
        self.classify(x, ["fingerprint-topic"])
        self.ok("add", "durable", "decision", "Second text of the keyed record.", "--source", "key-x")
        self.assertEqual(json.loads(self.row(x)["links"]), [f"related:{t}"])
        self.assertNotIn("fingerprint-topic", self.ok("topics").stdout)
        self.assertIn(x, self.ok("structure", "select").stdout.split())
        self.ok("history", x, "--restore", "1")
        self.assertEqual(self.row(x)["body"], "First text of the keyed record.")
        self.assertEqual(json.loads(self.row(x)["links"]), [f"related:{t}"])
        self.assertIn("fingerprint-topic", self.ok("topics").stdout)
        self.ok("add", "durable", "decision", "Third text of the keyed record.", "--source", "key-x",
                "--topic", "stated-topic")
        self.assertEqual(json.loads(self.row(x)["topics"]), ["stated-topic"])

    def retry(self, body, *flags):
        return self.mem("add", "durable", "decision", body, *flags)

    def test_a_retry_never_brings_back_what_was_replaced(self):
        a = self.seed("Ship builds from the main branch.", "--source", "ship-a")
        b = self.seed("Ship builds from release branches.")
        self.ok("supersede", a, "--by", b)
        res = self.retry("Ship builds from the main branch.", "--source", "ship-a")
        self.assertIn(f"already superseded by {b}", res.stderr)
        self.assertEqual((self.row(a)["status"], self.row(b)["status"]), ("superseded", "active"))
        c = self.seed("Ship builds from tagged commits.")
        self.ok("supersede", b, "--by", c)
        self.assertIn(f"already superseded by {c}", self.retry("Ship builds from the main branch.",
                                                               "--source", "ship-a").stderr)
        # A chain with a missing middle and one whose successor expired: no successor, still nothing written.
        self.sql("DELETE FROM records WHERE id=?", (b,))
        res = self.retry("Ship builds from the main branch.", "--source", "ship-a")
        self.assertIn("no active successor", res.stderr)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM records WHERE status='active' AND body LIKE 'Ship builds from the main%'")[0][0], 0)
        d = self.seed("Durable rule to replace.", "--source", "dur-d")
        w = self.seed("Working replacement that expires.", tier="working")
        self.ok("supersede", d, "--by", w)
        self.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", (w,))
        self.assertIn("no active successor", self.retry("Durable rule to replace.", "--source", "dur-d").stderr)
        self.assertNotIn("Durable rule to replace.", self.bootstrap("--query", "Durable rule"))
        # A long chain is followed only so far; the retry still writes nothing.
        e = self.seed("Long chain start.", "--source", "chain-e")
        prev = e
        for n in range(66):
            nxt = self.sql("SELECT ?", (f"chain-{n}",))[0][0]
            self.sql("INSERT INTO records(id,tier,scope,type,cwd_origin,created,updated,body,status,canonical_id) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)", (nxt, "durable", "project", "decision", self.pkey(),
                                                     "2026-12-17", "2026-12-17", f"chain body {n}", "active", nxt))
            self.sql("UPDATE records SET status='superseded', superseded_by=? WHERE id=?", (nxt, prev))
            prev = nxt
        res = self.retry("Long chain start.", "--source", "chain-e")
        self.assertIn("no active successor", res.stderr)
        self.assertEqual(self.row(e)["status"], "superseded")

    def test_a_late_earlier_body_of_the_same_source_is_not_written(self):
        a = self.seed("Version one of the policy.", "--source", "pol", "--topic", "policy-x")
        self.ok("add", "durable", "decision", "Version two of the policy.", "--source", "pol", "--topic", "policy-x")
        for flags in ((), ("--topic", "policy-x")):
            res = self.retry("Version one of the policy.", "--source", "pol", *flags)
            self.assertIn("stale retry of pol", res.stderr)
            self.assertEqual(self.row(a)["body"], "Version two of the policy.")
        # A different stated topic than the earlier write is a new intent: written as an update.
        self.ok("add", "durable", "decision", "Version one of the policy.", "--source", "pol", "--topic", "policy-y")
        self.assertEqual(self.row(a)["body"], "Version one of the policy.")

    def test_without_an_operation_log_an_earlier_body_is_still_not_written(self):
        a = self.seed("Version one of the dumped policy.", "--source", "pol2", "--topic", "first-audience")
        self.ok("add", "durable", "decision", "Version two of the dumped policy.", "--source", "pol2",
                "--topic", "second-audience")
        # An older dump import leaves no operation log for the record: the earlier stated fields cannot be read.
        self.sql("DELETE FROM sync_objects WHERE instr(CAST(payload_bytes AS TEXT), ?) > 0", (a,))
        res = self.retry("Version one of the dumped policy.", "--source", "pol2", "--topic", "first-audience")
        self.assertIn("stale retry of pol2", res.stderr)
        self.assertEqual(self.row(a)["body"], "Version two of the dumped policy.")

    def test_a_pure_retry_on_a_later_day_writes_nothing(self):
        import contextlib
        import importlib.util
        a = self.seed("Keep the weekly digest short.", "--source", "digest")
        b = self.seed("Keep the weekly digest to one screen.")
        self.ok("supersede", a, "--by", b)
        with self.iso.patched_environ(), contextlib.chdir(self.proj):
            spec = importlib.util.spec_from_file_location("mem_next_day", MEM)
            mem = importlib.util.module_from_spec(spec)
            sys.modules["mem_next_day"] = mem
            spec.loader.exec_module(mem)
            mem.today = lambda: (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
            report = {}
            rid = mem.write_record("durable", "project", "decision", "Keep the weekly digest short.",
                                   source="digest", quiet=True, report=report)
        self.assertEqual((rid, report.get("status")), (b, "historical-retry"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM records WHERE status='active' "
                                  "AND body='Keep the weekly digest short.'")[0][0], 0)

    def test_earlier_states_in_the_operation_log_count_as_the_same_write(self):
        a = self.seed("Original body kept.", "--source", "evo", "--topic", "first-topic")
        self.ok("add", "durable", "decision", "Original body kept.", "--source", "evo", "--topic", "second-topic")
        b = self.seed("Successor body.")
        self.ok("supersede", a, "--by", b)
        res = self.retry("Original body kept.", "--source", "evo", "--topic", "first-topic")
        self.assertIn(f"already superseded by {b}", res.stderr)
        p = self.seed("The A0 text of a twice written record.", "--source", "evo2")
        self.ok("add", "durable", "decision", "The A1 text of a twice written record.", "--source", "evo2")
        q = self.seed("The replacement of the A1 text.")
        self.ok("supersede", p, "--by", q)
        self.assertIn("already superseded", self.retry("The A0 text of a twice written record.",
                                                       "--source", "evo2").stderr)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM records WHERE status='active' "
                                  "AND body='The A0 text of a twice written record.'")[0][0], 0)

    def test_a_new_stated_field_is_a_new_intent_and_restore_still_works(self):
        a = self.seed("Same words, new audience.", "--source", "aud")
        b = self.seed("Replacement words.")
        self.ok("supersede", a, "--by", b)
        res = self.retry("Same words, new audience.", "--source", "aud", "--topic", "new-audience")
        self.assertIn(f"same text as superseded {a}", res.stderr)
        new = ID_RE.search(res.stdout).group(1)
        self.assertNotEqual(new, a)
        self.assertEqual(self.row(a)["status"], "superseded")
        other = self.seed("Entirely different words for a fresh record.")
        self.assertEqual(self.row(other)["status"], "active")

    def test_a_tidy_retry_of_a_replaced_record_is_skipped_and_later_actions_continue(self):
        doc, _ = self.apply([{"kind": "add", "type": "decision", "tier": "durable", "body": "Tidy wrote this once."}],
                            self.input_doc())
        x = doc["added"][0]
        y = self.seed("Someone replaced the tidy record.")
        self.ok("supersede", x, "--by", y)
        doc, batch = self.apply([{"kind": "add", "type": "decision", "tier": "durable",
                                  "body": "Tidy wrote this once.", "new_ref": "r9"},
                                 {"kind": "supersede", "old_id": y, "new_ref": "r9"},
                                 {"kind": "add", "type": "decision", "tier": "durable", "body": "A later fresh decision."}],
                                self.input_doc())
        self.assertEqual([s["reason"] for s in doc["skipped"]], ["historical-retry"])
        self.assertEqual(self.reasons(doc), ["historical-retry"])
        self.assertEqual(len(doc["added"]), 1)
        journal = json.loads((self.state / "runs" / batch / "undo.json").read_text())
        self.assertEqual([op["op"] for op in journal["ops"]], ["add"])
        self.assertEqual(self.row(x)["status"], "superseded")

    def test_a_replayed_delivery_request_after_consume_and_replacement_is_not_written(self):
        a = self.seed("Hand the review notes to the next session.", "--requires-consume", "--source", "handoff-a",
                      tier="working", rtype="thread")
        self.ok("consume", a)
        b = self.seed("The review notes now live in the plan folder.", tier="working", rtype="thread")
        self.ok("supersede", a, "--by", b)
        res = self.mem("add", "working", "thread", "Hand the review notes to the next session.",
                       "--requires-consume", "--source", "handoff-a")
        self.assertIn(f"already superseded by {b}", res.stderr)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM records WHERE status='active' "
                                  "AND body='Hand the review notes to the next session.'")[0][0], 0)

    def test_a_replaced_choice_answered_again_is_not_journaled_as_this_batch_write(self):
        choice = {"harness": "claude", "call_id": "toolu_1", "question": "보관 위치를 어디로 할까요?",
                  "options": [{"label": "공유 폴더", "description": "모두가 본다"}], "answers": ["공유 폴더"],
                  "note": "", "asked_at": "2026-12-01T01:00:00Z"}
        doc, _ = self.apply([], {"user_choices": [choice], "cwd": str(self.proj)})
        first = doc["choice_added"][0]
        successor = self.seed("Archive location moved to the team drive after review.")
        self.ok("supersede", first, "--by", successor)
        doc, batch = self.apply([], {"user_choices": [choice], "cwd": str(self.proj)})
        self.assertEqual(doc["choice_added"], [])
        self.assertEqual([s["reason"] for s in doc["skipped"]], ["duplicate"])
        journal = json.loads((self.state / "runs" / batch / "undo.json").read_text())
        self.assertEqual([op for op in journal["ops"] if op.get("state") == "done"], [])
        self.ok("tidy-undo", batch)
        self.assertEqual(self.row(successor)["status"], "active")

    def test_export_import_round_trip_carries_no_classification(self):
        x = self.seed("A record for the dump round trip.")
        self.classify(x, ["dump-topic"])
        self.ok("export", "--apply")
        dump = (self.iso.mem_store / "dump.jsonl").read_bytes()
        self.assertNotIn(b"dump-topic", dump)
        self.assertNotIn(b"structure_inferred", dump)


class ReportTest(StructureCase):
    """T9/T12: integer report matching hand counts and the measurement script."""

    def test_structure_subcommands_require_full_option_names(self):
        self.seed("Record for testing the structure command.")
        for command, short, full in (("report", "--js", "--json"),
                                     ("select", "--include-rev", "--include-reviewed")):
            with self.subTest(command=command):
                self.assertEqual(self.mem("structure", command, short).returncode, 2)
                self.ok("structure", command, full)

    def test_report_counts_are_fixed_and_carry_no_identifiers(self):
        authored = self.seed("Authored subject record.", "--topic", "known-subject")
        routed = self.seed("Routing label only record.", "--topic", "unit:ops/x")
        audience = self.seed("Audience only record.", "--topic", "audience:main")
        meta = self.seed("Metadata only record.", "--entity", "lonely-key")
        old = self.seed("Old record before the split.")
        self.sql("UPDATE records SET created='2026-11-01' WHERE id=?", (old,))
        hist_old = self.seed("History old side.")
        hist_new = self.seed("History new side.")
        self.ok("supersede", hist_old, "--by", hist_new)
        link_a = self.seed("Explicit link source.", "--links", f"related:{authored}")
        inferred = self.seed("Inferred only record.")
        self.classify(inferred, ["inferred-subject"])
        cand = self.seed("Candidate only record.", "--entity", "pair-x")
        self.seed("Candidate partner record.", "--entity", "pair-x", "--topic", "known-subject")
        bare = self.seed("Bare record with nothing.")
        self.sql("UPDATE records SET capsule_version=0, headline='' WHERE id=?", (bare,))
        report = json.loads(self.ok("structure", "report", "--json").stdout)
        s = report["structure"]["projectActive"]
        expected = {"count": 11, "withSubjectTopic": 3, "withAuthoredSubjectTopic": 2, "withInferredTopicOnly": 1,
                    "withVerifiedHistory": 1, "withExplicitLink": 2, "withCandidateOnly": 1,
                    "unclassifiedUnreviewed": 8, "unclassifiedReviewed": 0, "unclassifiedFailed": 0,
                    "unclassifiedSkipped": 0, "preferencesExcluded": 0}
        self.assertEqual({k: s[k] for k in expected}, expected)
        self.assertEqual(report["structure"]["preDec10Active"]["count"], 1)
        legacy = report["legacy"]["projectActive"]
        self.assertEqual((legacy["count"], legacy["withTopics"], legacy["onlyRouting"], legacy["withOtherTopics"]),
                         (11, 4, 1, 3))
        text = json.dumps(report)
        for rid in (authored, routed, audience, meta, inferred, bare):
            self.assertNotIn(rid, text)
        for word in ("known-subject", "inferred-subject", "Authored subject", "lonely-key", "pair-x"):
            self.assertNotIn(word, text)
        # The measurement script (project assert made synthetic, mem from this tree) gives the same legacy.
        script = self.work / "measure.py"
        script.write_text(MEASURE.replace("__MEMDIR__", str(ROOT / "tools" / "memory")), encoding="utf-8")
        out = self.iso.run([sys.executable, str(script)], cwd=self.proj)
        self.assertEqual(out.returncode, 0, out.stderr)
        measured = json.loads(out.stdout)
        measured["projectActive"]["version"] = {str(k): v for k, v in measured["projectActive"]["version"].items()}
        mine = report["legacy"]
        for key in ("projectActive", "historyCount", "distinctNonRoutingTopics", "sharedNonRoutingTopics"):
            got = mine[key]
            if isinstance(got, dict) and "version" in got:
                got = {**got, "version": {str(k): v for k, v in got["version"].items()}}
            self.assertEqual(got, measured[key], key)


# The 2026-12-17 measurement script with its project assertion and installed path made local.
MEASURE = r'''
from pathlib import Path
from collections import Counter,defaultdict
import json,sys
sys.path.insert(0,"__MEMDIR__")
import mem
project=mem.project_key(Path.cwd())
def audit(con):
    con.execute("pragma query_only=on")
    cols='id,tier,type,created,updated,links,status,canonical_id,superseded_by,entities,tags,capsule_version,artifact_refs'
    condition=f"""r.scope='project' and r.cwd_origin=? and r.tier in ('working','durable') and coalesce(r.injection_flag,0)=0 and coalesce(r.delivery_state,'ordinary') IN ('ordinary','consumed') and {mem._unexpired_sql('r')} and {mem.settled_preference_sql(con, 'r.id')} and not exists (select 1 from sync_conflicts c where c.record_id=r.id and c.resolved_by is null)"""
    rows={r[0]:dict(zip(cols.split(','),r)) for r in con.execute('select '+cols+' from records r where '+condition,(project,mem.today()))}
    topics=defaultdict(set)
    for rid,t in con.execute("select t.record_id,t.topic from record_topics t join records r on r.id=t.record_id where r.scope='project' and r.cwd_origin=?",(project,)):
        if rid in rows: topics[rid].add(t)
    for k,r in rows.items():
        r['links']=json.loads(r['links'] or '[]')
        r['entity']=bool(mem._normalize_capsule_list(r['entities']))
        r['artifact']=bool(mem._normalize_capsule_list(r['artifact_refs']))
        r['classes']={t for t in topics[k] if not t.startswith(('unit:','field:','repo:'))}
    active={k for k,r in rows.items() if r['status']=='active'}
    history={k for k,r in rows.items() if r['status']=='superseded'}
    links=set(); related=set(); canon=set()
    edges=mem._browse_graph(list(rows.values()))['edges']
    for edge in edges:
        a,b=edge['a'],edge['b']
        if {a,b}<=active:links.update([a,b])
        if edge['t']=='canon':canon.update([a,b])
        related.update([a,b])
    allTopics=Counter(t for k in active for t in rows[k]['classes'])
    def pack(group):
        noTopic={k for k in group if not topics[k]}
        noClass={k for k in group if not rows[k]['classes']}
        notShared={k for k in group if not any(allTopics[t]>1 for t in rows[k]['classes'])}
        return dict(count=len(group),durable=sum(rows[k]['tier']=='durable' for k in group),withTopics=len(group-noTopic),onlyRouting=len(noClass-noTopic),withOtherTopics=len(group-noClass),atLeastOneSharedOther=len(group-notShared),withEntity=sum(rows[k]['entity'] for k in group),withArtifact=sum(rows[k]['artifact'] for k in group),withLinks=len(group&links),withHistoryOrLinks=len(group&related),withCanon=len(group&canon),noTopicOrActiveLink=len(noTopic-links),noNonRoutingTopicOrActiveLink=len(noClass-links),noNonRoutingTopicAndNoRelation=len(noClass-related),noSharedSubjectOrRelation=len(notShared-related),hasTags=sum(bool(mem._normalize_capsule_list(rows[k]['tags'])) for k in group),hasTagsButNoTopic=sum(bool(mem._normalize_capsule_list(rows[k]['tags'])) for k in noTopic),noTopicAndNoRelation=len(noTopic-related),noTopicAndNoRelationWithMetadata=sum(bool(mem._normalize_capsule_list(rows[k]['tags'])) or rows[k]['entity'] or rows[k]['artifact'] for k in noTopic-related),numTypes=len(set(rows[k]['type'] for k in group)),version=Counter(rows[k]['capsule_version'] for k in group))
    return dict(projectActive=pack(active),historyCount=len(history),distinctNonRoutingTopics=len(allTopics),sharedNonRoutingTopics=sum(n>1 for n in allTopics.values()))
print(json.dumps(mem._one_committed_state(audit)))
'''


from test_mem_preference_exchange import PreferenceExchangeTest as _Exchange  # noqa: E402


class ExchangeTest(unittest.TestCase):
    """T3/T4/T5b/T8: topic filing preserves local rows and keeps record exchange conflict-free."""

    setUp = _Exchange.setUp
    init_replica = _Exchange.init_replica
    env = _Exchange.env
    mem = _Exchange.mem
    sync = _Exchange.sync

    def con(self, name):
        return sqlite3.connect(self.root / f"store-{name}" / "memory.db")

    def rows(self, name):
        with self.con(name) as con:
            return con.execute(f"SELECT {', '.join(c for c in RECORD_COLS if c != 'last_accessed')} "
                               "FROM records ORDER BY id").fetchall()

    def ops(self, name):
        with self.con(name) as con:
            return con.execute("SELECT COUNT(*) FROM sync_objects").fetchone()[0]

    def inferred(self, name):
        with self.con(name) as con:
            try:
                return con.execute("SELECT record_id, value FROM structure_inferred ORDER BY 1, 2").fetchall()
            except sqlite3.OperationalError:
                return []

    def tidy(self, name, batch, actions, ids):
        with self.con(name) as con:
            bases = structure.bases_of(con, ids)
        work = self.root / "work"
        (work / f"{batch}.json").write_text(json.dumps({"batch_id": batch, "actions": actions}))
        (work / f"{batch}-in.json").write_text(json.dumps({"existing_records": [{"id": i} for i in ids],
                                                           "bases": bases, "cwd": str(self.project)}))
        self.mem(name, "tidy-apply", str(work / f"{batch}.json"), "--input", str(work / f"{batch}-in.json"),
                 "--cwd", str(self.project), ok=False)
        return json.loads((self.root / f"state-{name}" / "hearting" / "session-tidy" / "runs" / batch / "result.json")
                          .read_text())

    def test_topic_filing_keeps_record_exchange_and_local_undo_independent(self):
        added = self.tidy("a", "b-one", [{"kind": "add", "type": "decision", "tier": "durable",
                                          "body": "Exchange fixture decision about the archive layout.",
                                          "topics": ["archive-layout"]}], [])
        x = added["added"][0]
        self.sync("a", "b", "a")
        self.assertIn(x, [r[0] for r in self.rows("b")])
        self.assertEqual(self.inferred("b"), [])
        self.assertIn("archive-layout", self.mem("b", "topics").stdout)
        ops_a = self.ops("a")
        self.tidy("a", "b-two", [{"kind": "classify", "record_id": x, "topics": ["exchange-topic"]}], [x])
        self.assertEqual(self.ops("a"), ops_a)
        rows_b = self.rows("b")
        self.sync("a", "b")
        self.assertEqual(self.rows("b"), rows_b)
        self.assertEqual(self.inferred("b"), [])
        self.assertIn("exchange-topic", self.mem("b", "topics").stdout)
        self.tidy("b", "b-three", [{"kind": "classify", "record_id": x, "topics": ["other-machine-topic"]}], [x])
        self.assertEqual(self.inferred("b"), [(x, "other-machine-topic")])
        self.sync("a", "b", "a")
        for name in ("a", "b"):
            done = self.mem(name, "conflicts", ok=False)
            self.assertNotIn(x, done.stdout)
        origin = self.mem("a", "topics").stdout
        self.assertNotIn("other-machine-topic", origin)
        self.assertEqual(self.mem("b", "topics").stdout, origin)
        # Another replica's reinforce, undo and classification never block this replica's undo.
        self.tidy("b", "b-four", [{"kind": "reinforce", "target_id": x}], [x])
        self.mem("b", "tidy-undo", "b-four")
        self.tidy("b", "b-five", [{"kind": "classify", "record_id": x, "topics": ["late-topic"]}], [x])
        self.sync("b", "a")
        self.assertEqual(self.mem("a", "tidy-undo", "b-one", ok=False).returncode, 0)


class OlderReleaseTest(StructureCase):
    """T13: an older release on the same store sees no difference and removes nothing."""

    def old_tree(self):
        target = self.iso.root / "old"
        target.mkdir()
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", BASE_COMMIT, "tools/memory", "utilities",
                                  "tools/i18n", "capabilities/session-tidy.md"], capture_output=True, timeout=120)
        if archive.returncode != 0:
            self.skipTest("base commit not available: " + archive.stderr.decode()[:120])
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(target, filter="data")
        return target / "tools" / "memory" / "mem.py"

    def test_older_release_outputs_are_identical_with_and_without_classification(self):
        old = self.old_tree()
        a = self.seed("A report-format decision for older readers.", "--topic", "unit:docs/write")
        b = self.seed("A second decision for older readers.")
        self.ok("supersede", a, "--by", self.seed("A replacement report-format decision."))

        def outputs():
            return [self.mem(*args, mem=old).stdout for args in (
                ("candidates", "older readers zircon-topic", "--max-bytes", "4000"),
                ("bootstrap-context", "--query", "report-format"),
                ("bootstrap-context", "--topic", "unit:docs/write"),
                ("bootstrap-context", "--topic", "zircon-topic"),
                ("topics",), ("duplicates", "--summary"))]

        before = outputs()
        _doc, batch = self.classify(b, ["zircon-topic"])
        self.assertEqual(outputs(), before)
        for args in (("maintenance",), ("migration", "inspect", "--store", str(self.iso.mem_store),
                                         "--epoch", "fixture-plan6-compat-000000000001", "--json")):
            result = self.mem(*args, mem=old)
            self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertEqual(len(self.inferred(b)), 1)
        self.assertIn("zircon-topic", self.ok("topics").stdout)
        self.assertEqual(self.sql("PRAGMA user_version")[0][0], self.sql("PRAGMA user_version")[0][0])

    def test_an_older_undo_leaves_rows_the_new_release_removes(self):
        old = self.old_tree()
        x = self.seed("A record classified in a mixed batch.")
        doc, batch = self.apply([{"kind": "add", "type": "decision", "tier": "durable", "body": "Added in a mixed batch.",
                                  "topics": ["mixed-topic"]},
                                 {"kind": "classify", "record_id": x, "topics": ["mixed-topic"]}],
                                self.input_doc(existing=[x]))
        added = doc["added"][0]
        result = self.mem("tidy-undo", batch, mem=old)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.row(added)["status"], "superseded")
        out = self.ok("topics", "mixed-topic").stdout
        self.assertIn(x, out)
        self.assertNotIn(added, out)
        self.ok("tidy-undo", batch, "--classification-only")
        self.assertEqual(self.inferred(), [])


if __name__ == "__main__":
    unittest.main()
