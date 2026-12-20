#!/usr/bin/env python3
"""Relation file for a viewing app (memory-system D-95): ``mem structure graph [--out FILE]``.

A new private local file of file-local numbers and fixed words only: current/past records, confirmed
replacement, explicit and inferred links, topic membership.  Every command runs in ``tidy_isolation``
with synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import re
import sqlite3
import stat
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools" / "memory"))

from test_mem_structure import StructureCase  # noqa: E402
import structure  # noqa: E402

TOPIC = "monthly-sales-table"
R1_BODY = "월별 매출표에 제품 환불 수량을 음수로 표시한다. 출고량과 구분한다."
R1_TITLE = "월별 매출표의 환불 수량 표기"
R2_BODY = ("이 프로젝트에서 월별 매출표를 작성할 때 폐점일(휴무일)은 합계 계산에서 제외한다. "
           "이유: 휴무를 매출 0원으로 집계하면 일평균이 왜곡되기 때문이다. (사용자 결정, 2026-12-18)")
R3_BODY = "월별 매출표에 제품 환불 수량을 괄호로 표시한다."
GRAMMAR = re.compile(
    r'\{"version":1,"topics":\[(\{"id":"T[1-9][0-9]*"\},?)*\],"records":\['
    r'(\{"id":"R[1-9][0-9]*","state":"(active|superseded)"\},?)*\],"edges":\['
    r'(\{"source":"R[1-9][0-9]*","target":"[RT][1-9][0-9]*","kind":"(replaced_by|related|topic)",'
    r'"basis":"(confirmed|inferred)"\},?)*\]\}\n')
LIMIT_LINES = (
    "  Local file only; nothing was sent. Topic names, titles, record ids, paths and text are left out; "
    "numbers are new on every run.",
    "  The shape of the links can still point to particular records: keep the file private. An app on another "
    "device reads it only if you copy the file there.")
OTHER = "git:example.com/other/repo"


class GraphCase(StructureCase):

    def approved_case(self):
        r1 = self.seed(R1_BODY, "--headline", R1_TITLE)
        r2 = self.seed(R2_BODY)
        r3 = self.seed(R3_BODY)
        self.ok("supersede", r3, "--by", r1)
        actions = [{"kind": "classify", "record_id": r1, "topics": [TOPIC], "candidates": []},
                   {"kind": "classify", "record_id": r2, "topics": [TOPIC], "candidates": [r1]}]
        doc, _batch = self.apply(actions, self.input_doc(existing=[r1, r2]))
        self.assertEqual(sorted(doc["classified"]), sorted([r1, r2]), doc)
        return r1, r2, r3

    def graph_file(self, name="g.json", *extra_args):
        target = self.work / name
        result = self.mem("structure", "graph", "--out", str(target), *extra_args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return target, result

    def load(self, path):
        raw = path.read_bytes()
        self.assertRegex(raw.decode("ascii"), r"\A" + GRAMMAR.pattern + r"\Z")
        doc = json.loads(raw)
        self.assertEqual(structure.graph_problems(doc), [])
        return doc

    def in_process(self, rng):
        """``structure.graph`` on this store with a given generator (the private map stays here)."""
        import importlib
        with self.iso.patched_environ():
            import mem
            mem = importlib.reload(mem)
            con = sqlite3.connect((self.iso.mem_store / "memory.db").as_uri() + "?mode=ro", uri=True)
            try:
                return structure.graph(mem, con, self.pkey(), rng=rng)
            finally:
                con.close()

    def infer(self, rid, topic=None, candidate=None, project=None, batch="sql-batch"):
        con = self.db()
        try:
            structure.ensure_tables(con)
            basis = structure.record_basis(con, rid)
            if topic is not None:
                row = (rid, "topic", " ".join(topic.split()), structure.topic_key(topic), batch,
                       project or self.pkey(), "structure", basis, None, "2026-12-18T00:00:00.000000Z")
            else:
                row = (rid, "candidate", candidate, candidate, batch, project or self.pkey(), "structure", basis,
                       structure.record_basis(con, candidate), "2026-12-18T00:00:00.000000Z")
            con.execute(f"INSERT OR IGNORE INTO {structure.INFERRED_TABLE} VALUES (?,?,?,?,?,?,?,?,?,?)", row)
            con.commit()
        finally:
            con.close()

    def clone(self, rid, new_id, **changes):
        cols = [row[1] for row in self.sql("PRAGMA table_info(records)")]
        picked = ", ".join("?" if c == "id" else c for c in cols)
        self.sql(f"INSERT INTO records({', '.join(cols)}) SELECT {picked} FROM records WHERE id=?", (new_id, rid))
        for column, value in changes.items():
            self.sql(f"UPDATE records SET {column}=? WHERE id=?", (value, new_id))
        return new_id

    @staticmethod
    def edges_of(doc):
        return Counter((e["kind"], e["basis"]) for e in doc["edges"])


class GraphShapeTest(GraphCase):

    def test_the_approved_case_gives_the_approved_shape(self):
        r1, r2, r3 = self.approved_case()
        path, _ = self.graph_file()
        doc = self.load(path)
        fixture = {"version": 1, "topics": [{"id": "T1"}],
                   "records": [{"id": "R1", "state": "active"}, {"id": "R2", "state": "active"},
                               {"id": "R3", "state": "superseded"}],
                   "edges": [{"source": "R3", "target": "R1", "kind": "replaced_by", "basis": "confirmed"},
                             {"source": "R2", "target": "R1", "kind": "related", "basis": "inferred"},
                             {"source": "R1", "target": "T1", "kind": "topic", "basis": "inferred"},
                             {"source": "R2", "target": "T1", "kind": "topic", "basis": "inferred"}]}
        self.assertEqual(Counter(r["state"] for r in doc["records"]), Counter(r["state"] for r in fixture["records"]))
        self.assertEqual(len(doc["topics"]), 1)
        self.assertEqual(self.edges_of(doc), self.edges_of(fixture))
        got, private = self.in_process(random.Random(7))
        n = private["records"]
        t = private["topics"][structure.topic_key(TOPIC)]
        self.assertEqual({(e["source"], e["target"], e["kind"], e["basis"]) for e in got["edges"]}, {
            (n[r3], n[r1], "replaced_by", "confirmed"), (n[r2], n[r1], "related", "inferred"),
            (n[r1], t, "topic", "inferred"), (n[r2], t, "topic", "inferred")})
        self.assertEqual({r["id"]: r["state"] for r in got["records"]},
                         {n[r1]: "active", n[r2]: "active", n[r3]: "superseded"})

    def test_the_file_alone_rebuilds_history_links_and_topics(self):
        a = self.seed("첫 번째 보고서 양식은 두 단으로 쓴다는 결정이다.")
        b = self.seed("두 번째 보고서 양식은 세 단으로 쓴다는 결정이다.")
        c = self.seed("세 번째 보고서 양식은 네 단으로 쓴다는 결정이다.")
        self.ok("supersede", a, "--by", b)
        self.ok("supersede", b, "--by", c)
        e = self.seed("배포 전에 변경 기록을 다시 읽는다는 규칙이다.")
        d = self.seed("배포 순서는 변경 기록 확인 뒤에 정한다는 규칙이다.", "--links", f"related:{e}")
        f = self.seed("정산표의 합계 행은 맨 아래에 둔다는 결정이다.", "--topic", "ledger-layout")
        g = self.seed("정산표의 머리 행은 굵게 쓴다는 결정이다.")
        self.infer(g, topic="ledger-layout")
        self.infer(f, candidate=g)
        self.infer(e, topic="release-steps")
        self.infer(d, topic="release-steps")
        doc = self.load(self.graph_file()[0])
        state = {r["id"]: r["state"] for r in doc["records"]}
        current = {k for k, v in state.items() if v == "active"}
        past = {k for k, v in state.items() if v == "superseded"}
        self.assertEqual((len(current), len(past)), (5, 2))
        newer = {e_["source"]: e_["target"] for e_ in doc["edges"] if e_["kind"] == "replaced_by"}
        chains = []
        for start in past - set(newer.values()):
            chain = [start]
            while chain[-1] in newer:
                chain.append(newer[chain[-1]])
            chains.append([state[x] for x in chain])
        self.assertEqual(chains, [["superseded", "superseded", "active"]])
        related = Counter(e_["basis"] for e_ in doc["edges"] if e_["kind"] == "related")
        self.assertEqual(related, Counter({"confirmed": 1, "inferred": 1}))
        groups = Counter()
        for e_ in doc["edges"]:
            if e_["kind"] == "topic":
                groups[e_["target"]] += 1
        self.assertEqual(sorted(groups.values()), [2, 2])
        self.assertEqual(Counter(e_["basis"] for e_ in doc["edges"] if e_["kind"] == "topic"),
                         Counter({"inferred": 3, "confirmed": 1}))
        # Each edge joins what the fixture joined (checked through the private map in this process).
        got, private = self.in_process(random.Random(3))
        n = private["records"]
        self.assertIn((n[a], n[b], "replaced_by", "confirmed"), {tuple(x.values()) for x in got["edges"]})
        self.assertIn((n[d], n[e], "related", "confirmed"), {tuple(x.values()) for x in got["edges"]})
        self.assertIn((n[f], n[g], "related", "inferred"), {tuple(x.values()) for x in got["edges"]})

    def test_authored_and_inferred_names_meet_on_one_topic_key(self):
        a = self.seed("월간 매출 요약은 표 아래에 쓴다는 결정이다.", "--topic", "monthly  sales")
        b = self.seed("월간 매출 표의 열 너비는 고정한다는 결정이다.")
        self.infer(a, topic="Monthly sales")
        self.infer(b, topic="MONTHLY SALES")
        doc = self.load(self.graph_file()[0])
        self.assertEqual(len(doc["topics"]), 1)
        topic_edges = sorted(e["basis"] for e in doc["edges"] if e["kind"] == "topic")
        self.assertEqual(topic_edges, ["confirmed", "inferred"])
        got, private = self.in_process(random.Random(5))
        n = private["records"]
        self.assertEqual({(e["source"], e["basis"]) for e in got["edges"] if e["kind"] == "topic"},
                         {(n[a], "confirmed"), (n[b], "inferred")})

    def test_without_classification_only_confirmed_edges_remain(self):
        a = self.seed("분류 표가 없는 저장소의 첫 결정이다.")
        b = self.seed("분류 표가 없는 저장소의 두 번째 결정이다.", "--links", f"related:{a}")
        self.ok("supersede", a, "--by", self.seed("분류 표가 없는 저장소의 첫 결정을 바꾼 결정이다."))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM sqlite_master WHERE name=?", (structure.INFERRED_TABLE,))[0][0], 0)
        path, result = self.graph_file()
        doc = self.load(path)
        self.assertNotIn("inferred", [e["basis"] for e in doc["edges"]])
        self.assertIn("inferred 0)", result.stdout)
        self.assertEqual(self.edges_of(doc), Counter({("replaced_by", "confirmed"): 1, ("related", "confirmed"): 1}))
        self.assertTrue(b)


class GraphPrivacyTest(GraphCase):

    def test_nothing_private_is_in_the_file(self):
        marker = "PRIVATE-BODY-7f3a9c"
        r1 = self.seed(f"{marker} 비공개 본문 하나: 고객 이름은 김철수다.", "--headline", "PRIVATE-TITLE-one",
                       "--topic", "private-topic-authored", "--tags", "PRIVATE-TAG", "--entity", "PRIVATE-ENTITY",
                       "--artifact-ref", "plans/PRIVATE-REF/plan.md", "--source", "PRIVATE-SOURCE")
        r2 = self.seed(f"{marker} 비공개 본문 둘: 계좌 번호는 따로 둔다.", "--links", f"related:{r1}")
        r3 = self.seed(f"{marker} 비공개 본문 셋: 예전 결정이다.")
        self.ok("supersede", r3, "--by", r2)
        doc, batch = self.apply([{"kind": "classify", "record_id": r2, "topics": ["private-topic-inferred"],
                                  "candidates": [r1]}], self.input_doc(existing=[r1, r2]))
        path, result = self.graph_file()
        raw = path.read_bytes()
        con = self.db()
        try:
            bases = list(structure.bases_of(con, [r1, r2, r3]).values())
        finally:
            con.close()
        forbidden = [r1, r2, r3, *(r[-6:] for r in (r1, r2, r3)), *(r.split("_")[1] for r in (r1, r2, r3)),
                     marker, "PRIVATE", "private-topic", "김철수", "decision", "durable", "project", "2026-",
                     str(self.proj), self.pkey(), batch, *bases, *(b[:16] for b in bases), "plans/"]
        for item in forbidden:
            with self.subTest(item=item[:30]):
                self.assertNotIn(item.encode("utf-8"), raw)
                self.assertNotIn(json.dumps(item).strip('"').encode("ascii"), raw)
        self.assertRegex(raw.decode("ascii"), r"\A" + GRAMMAR.pattern + r"\Z")
        for item in (r1, r2, r3, marker):
            self.assertNotIn(item, result.stdout + result.stderr)

    def test_the_fence_and_withdrawn_classification_stay_out(self):
        base = self.seed("울타리 안의 기준 결정이며 주제를 하나 가진다.")
        self.infer(base, topic="fence-topic")
        hidden = {}
        for name in ("global", "other", "pending", "flagged", "expired", "conflict", "stale", "undone", "orphan"):
            hidden[name] = self.seed(f"울타리 밖으로 보낼 기록 {name} 입니다.", "--links", f"related:{base}")
        for name in ("pending", "flagged", "expired", "conflict", "stale"):
            self.infer(hidden[name], topic="fence-topic")
            self.infer(hidden[name], candidate=base)
        self.sql("UPDATE records SET scope='global' WHERE id=?", (hidden["global"],))
        self.infer(hidden["global"], topic="fence-topic")
        self.sql("UPDATE records SET cwd_origin=? WHERE id=?", (OTHER, hidden["other"]))
        self.infer(hidden["other"], topic="fence-topic")
        self.infer(hidden["other"], topic="fence-topic", project=OTHER)
        self.sql("UPDATE records SET delivery_state='pending' WHERE id=?", (hidden["pending"],))
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (hidden["flagged"],))
        self.sql("UPDATE records SET tier='working', expires='2000-01-01' WHERE id=?", (hidden["expired"],))
        self.sql("INSERT INTO sync_conflicts(project_key, record_id, op_id, diagnostic_id) VALUES (?,?,?,?)",
                 (self.pkey(), hidden["conflict"], "op-1", "d-1"))
        # A classification whose record changed, and one a batch undo removed.
        self.sql("UPDATE records SET links='[]' WHERE id=?", (hidden["stale"],))
        self.sql("UPDATE records SET body=body||' (고침)' WHERE id=?", (hidden["stale"],))
        self.apply([{"kind": "classify", "record_id": hidden["undone"], "topics": ["fence-topic"],
                     "candidates": [base]}], self.input_doc(existing=[hidden["undone"], base]), batch="undo-me")
        self.ok("tidy-undo", "undo-me", "--classification-only")
        self.sql("UPDATE records SET links='[]' WHERE id=?", (hidden["undone"],))
        # A past record whose successor is outside the fence is not reached.
        successor = self.seed("고아가 될 기록을 대체한 결정이지만 표시되지 않는다.")
        self.ok("supersede", hidden["orphan"], "--by", successor)
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (successor,))
        # Two records sharing an entity make a mechanical candidate: never in the file.
        m1 = self.seed("공유 개체를 가진 첫 결정이다.", "--entity", "shared-entity-x")
        m2 = self.seed("공유 개체를 가진 두 번째 결정이다.", "--entity", "shared-entity-x")
        doc = self.load(self.graph_file()[0])
        got, private = self.in_process(random.Random(11))
        self.assertEqual(set(private["records"]), {base, hidden["stale"], hidden["undone"], m1, m2})
        self.assertEqual(len(doc["records"]), 5)
        self.assertEqual(Counter(r["state"] for r in doc["records"]), Counter({"active": 5}))
        # Only the base's own topic; the stale and undone records keep no inferred edge.
        self.assertEqual(self.edges_of(doc), Counter({("topic", "inferred"): 1}))
        self.assertEqual(got["edges"], [{"source": private["records"][base], "target": "T1", "kind": "topic",
                                         "basis": "inferred"}])


class GraphFileTest(GraphCase):

    def test_numbers_are_new_on_every_run_and_hide_the_order(self):
        first = self.seed("사슬의 첫 기록이며 이후 열아홉 번 대체된다.")
        ids = [first]
        for n in range(1, 20):
            ids.append(self.clone(first, f"decision_chain-{n:02d}_{n:06x}", body=f"사슬의 {n}번째 기록이다."))
        for older, newer in zip(ids, ids[1:]):
            self.sql("UPDATE records SET status='superseded', superseded_by=? WHERE id=?", (newer, older))
        mapping = {}
        for seed in (1, 2):
            doc, private = self.in_process(random.Random(seed))
            self.assertEqual(structure.graph_problems(doc), [])
            mapping[seed] = private["records"]
            in_order = [private["records"][rid] for rid in sorted(private["records"])]
            self.assertNotEqual(in_order, [f"R{k}" for k in range(1, 21)])
        self.assertNotEqual(mapping[1], mapping[2])
        files = [self.graph_file(f"g{k}.json")[0].read_bytes() for k in range(3)]
        for raw in files:
            doc = json.loads(raw)
            self.assertEqual(len(doc["records"]), 20)
            self.assertEqual(Counter(e["kind"] for e in doc["edges"]), Counter({"replaced_by": 19}))
        # A 20-record chain has no symmetry: equal files would need the same permutation (≤ 3/20!).
        self.assertGreaterEqual(len(set(files)), 2)

    def test_store_and_existing_files_are_left_alone(self):
        self.approved_case()
        db = self.iso.mem_store / "memory.db"

        def store_state():
            files = {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                     for p in self.iso.mem_store.glob("memory.db*")}
            return files, self.snapshot(), self.inferred(), self.sql(f"SELECT * FROM {structure.REVIEW_TABLE}")

        agent_memory = self.iso.xdg_state / "agent-memory"
        before_state = store_state()
        before_files = sorted(p.name for p in agent_memory.rglob("*")) if agent_memory.exists() else []
        path, result = self.graph_file("new.json")
        self.assertEqual(store_state(), before_state)
        after_files = sorted(p.name for p in agent_memory.rglob("*")) if agent_memory.exists() else []
        self.assertEqual(after_files, before_files)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.work.iterdir() if p.name.endswith(".tmp")], [])
        # Existing paths: a file, a symbolic link and a folder are never replaced.
        existing = self.work / "keep.json"
        existing.write_text("person's file\n")
        link = self.work / "link.json"
        link.symlink_to(existing)
        folder = self.work / "folder.json"
        folder.mkdir()
        for target in (existing, link, folder):
            with self.subTest(target=target.name):
                mtime = existing.stat().st_mtime_ns
                res = self.mem("structure", "graph", "--out", str(target))
                self.assertEqual(res.returncode, 1)
                self.assertEqual(res.stdout, "")
                self.assertIn(f"[graph] {target} already exists; nothing written", res.stderr)
                self.assertEqual(existing.read_text(), "person's file\n")
                self.assertEqual(existing.stat().st_mtime_ns, mtime)
        self.assertTrue(link.is_symlink())
        self.assertTrue(folder.is_dir())
        self.assertEqual([p.name for p in self.work.iterdir() if p.name.endswith(".tmp")], [])
        # The default place is the user state folder.
        res = self.ok("structure", "graph")
        made = sorted(agent_memory.glob("memory-graph-*.json"))
        self.assertEqual(len(made), 1)
        self.assertIn(f"graph (private, 0600): {made[0]}", res.stdout)
        self.assertEqual(stat.S_IMODE(made[0].stat().st_mode), 0o600)
        self.assertEqual(store_state(), before_state)
        self.assertTrue(db.exists())

    def test_the_command_tells_its_limits(self):
        r1, r2, r3 = self.approved_case()
        path, result = self.graph_file()
        self.assertEqual(result.stdout.splitlines(), [
            f"graph (private, 0600): {path}",
            "  records 3 (current 2, past 1) · topics 1 · edges 4 (confirmed 1, inferred 3)", *LIMIT_LINES])
        self.assertEqual(result.stderr, "")
        for rid in (r1, r2, r3):
            self.assertNotIn(rid, result.stdout)
        # Failures: stdout stays empty, the reason goes to stderr, nothing is written.
        exists = self.mem("structure", "graph", "--out", str(path))
        self.assertEqual((exists.returncode, exists.stdout), (1, ""))
        self.assertIn("already exists; nothing written", exists.stderr)
        locked = self.work / "locked"
        locked.mkdir(mode=0o500)
        self.addCleanup(locked.chmod, 0o700)
        denied = self.mem("structure", "graph", "--out", str(locked / "g.json"))
        self.assertEqual((denied.returncode, denied.stdout), (1, ""))
        self.assertRegex(denied.stderr, r"^\[graph\] not written: PermissionError: ")
        self.assertEqual(list(locked.iterdir()), [])
        blocker = self.work / "a-file"
        blocker.write_text("not a folder\n")
        under_file = self.mem("structure", "graph", "--out", str(blocker / "g.json"))
        self.assertEqual((under_file.returncode, under_file.stdout), (1, ""))
        self.assertRegex(under_file.stderr, r"^\[graph\] not written: NotADirectoryError: ")
        self.assertEqual(blocker.read_text(), "not a folder\n")
        forced = self.iso.run([sys.executable, "-c", (
            "import sys; memdir, out = sys.argv[1], sys.argv[2]; sys.path.insert(0, memdir); import structure; "
            "structure.graph_problems = lambda doc: ['forced']; import runpy; "
            "sys.argv = [memdir + '/mem.py', 'structure', 'graph', '--out', out]; "
            "runpy.run_path(memdir + '/mem.py', run_name='__main__')"),
            str(ROOT / "tools" / "memory"), str(self.work / "forced.json")], cwd=self.proj)
        self.assertEqual((forced.returncode, forced.stdout), (1, ""), forced.stderr)
        self.assertIn("[graph] internal check failed; nothing written", forced.stderr)
        self.assertFalse((self.work / "forced.json").exists())
        db = self.iso.mem_store / "memory.db"
        for suffix in ("-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        db.write_bytes(b"not a database at all, only bytes" * 200)
        broken = self.mem("structure", "graph", "--out", str(self.work / "broken.json"))
        self.assertEqual((broken.returncode, broken.stdout), (1, ""))
        self.assertRegex(broken.stderr, r"\[graph\] store unreadable: \w+")
        self.assertFalse((self.work / "broken.json").exists())

    def test_graph_options_need_full_names(self):
        self.seed("옵션 이름 시험을 위한 평범한 결정 하나다.")
        for args in (("--ou", str(self.work / "x.json")), ("--names",), ("--out", str(self.work / "y.json"), "--text")):
            with self.subTest(args=args):
                res = self.mem("structure", "graph", *args)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
